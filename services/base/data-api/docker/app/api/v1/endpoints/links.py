from __future__ import annotations

import base64
from typing import Literal
from uuid import UUID

from app.auth import Access, get_access, home_project, require_entity_access, restrict
from app.db.models import DataEntityORM, EntityLinkORM
from app.db.session import get_async_db
from app.models.domain import EntityLink, EntityLinkCreate
from app.models.events import EventAction
from app.services.entity_repository import link_from_orm
from data_api_auth import Right
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import func, literal, select, true, tuple_, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .helpers import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    StrictJSONRoute,
    broadcast_link_event,
    pg_sqlstate,
    validate_no_cycle,
)

router = APIRouter(prefix="/entities", tags=["links"], route_class=StrictJSONRoute)


class EntityLinkPage(BaseModel):
    items: list[EntityLink]
    next_cursor: str | None = Field(None, description="Pass this cursor to fetch the next page of links")


class EntityLinkCounts(BaseModel):
    outgoing: dict[str, int] = Field(default_factory=dict, description="Outgoing link count per link type")
    incoming: dict[str, int] = Field(default_factory=dict, description="Incoming link count per link type")


# Opaque to clients: base64url of the JSON position (link_type, other end's id).
_CURSOR = TypeAdapter(tuple[str, UUID])
_INVALID_CURSOR = "Invalid cursor; pass the next_cursor of a previous page unchanged"


def _encode_cursor(link_type: str, peer_id: UUID) -> str:
    return base64.urlsafe_b64encode(_CURSOR.dump_json((link_type, peer_id))).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, UUID]:
    try:
        position = _CURSOR.validate_json(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_INVALID_CURSOR) from exc
    # Postgres text cannot hold NUL; the comparison would fail in the database.
    if "\x00" in position[0]:
        raise HTTPException(status_code=400, detail=_INVALID_CURSOR)
    return position


def _normalize_link_type(value: str) -> str:
    token = value.strip().lower()
    if not token:
        raise HTTPException(status_code=400, detail="link_type must not be empty")
    return token


@router.post(
    "/{entity_id}/links",
    response_model=EntityLink,
    summary="Create a directed link from this entity to another",
)
async def create_link(
    entity_id: UUID,
    body: EntityLinkCreate,
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> EntityLink:
    """A link belongs to its source: it needs metadata write there, and metadata read on the target by the
    token alone, as the Project header names the source."""
    link_type = _normalize_link_type(body.link_type)
    if entity_id == body.target_id:
        raise HTTPException(status_code=400, detail="Entity cannot link to itself")
    source_project = await require_entity_access(db, access, entity_id, Right.METADATA_WRITE)
    target_project = await require_entity_access(db, access, body.target_id, narrowed=False)

    CONTAINS_LINK_TYPE = "contains"
    if link_type == CONTAINS_LINK_TYPE:
        await validate_no_cycle(db, entity_id, body.target_id, link_type)

    orm = EntityLinkORM(
        source_id=entity_id,
        target_id=body.target_id,
        link_type=link_type,
        properties=dict(body.properties or {}),
    )
    db.add(orm)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        # The foreign keys, not a lookup beforehand, decide existence: an entity
        # could still be deleted between such a lookup and this commit.
        if pg_sqlstate(exc) == FOREIGN_KEY_VIOLATION:
            raise HTTPException(status_code=404, detail="Entity not found") from exc
        if pg_sqlstate(exc) == UNIQUE_VIOLATION:
            raise HTTPException(
                status_code=409,
                detail="A link with this source, target, and type already exists",
            ) from exc
        raise

    # Read back before the commit: right after it, deleting either end may already have deleted the link.
    await db.refresh(orm)
    link = link_from_orm(orm)
    await db.commit()
    await broadcast_link_event(EventAction.CREATED, link, source_project, target_project)
    return link


@router.delete(
    "/{source_id}/links/{link_id}",
    status_code=204,
    summary="Delete a directed link",
)
async def delete_link(
    source_id: UUID,
    link_id: UUID,
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    source_project = await require_entity_access(db, access, source_id, Right.METADATA_WRITE)
    stmt = select(EntityLinkORM, home_project(EntityLinkORM.target_id)).where(
        EntityLinkORM.id == link_id, EntityLinkORM.source_id == source_id
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Link not found")

    orm, target_project = row
    link = link_from_orm(orm)
    await db.delete(orm)
    await db.commit()
    await broadcast_link_event(EventAction.DELETED, link, source_project, target_project)
    return Response(status_code=204)


@router.get(
    "/{entity_id}/links",
    response_model=EntityLinkPage,
    responses={400: {"description": "Invalid cursor or empty link_type"}},
    summary="List an entity's links in one direction, ordered by (link_type, other end)",
)
async def list_links(
    entity_id: UUID,
    direction: Literal["outgoing", "incoming"],
    link_type: str | None = None,
    peer_id: UUID | None = Query(None, description="Only links whose other end is this entity"),
    cursor: str | None = Query(None, description="next_cursor of the previous page"),
    limit: int = Query(100, ge=1, le=1000),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> EntityLinkPage:
    """Page through the links whose source (outgoing) or target (incoming) is this entity.

    The cursor is a position in (link_type, other end) order, not a link, so deleting links
    never invalidates it: every link that exists for the whole walk is returned exactly once;
    links created or deleted meanwhile may or may not be. Pages are no snapshot. With other
    filters than the previous page, a cursor yields the matching links after that position.

    A link is visible to whoever can read either end, so every link of a readable entity is listed,
    also those whose other end the caller cannot read. A link belongs to its source: whoever cannot read
    the source gets its properties empty.
    """
    after = _decode_cursor(cursor) if cursor is not None else None
    await require_entity_access(db, access, entity_id)
    own, peer = (
        (EntityLinkORM.source_id, EntityLinkORM.target_id)
        if direction == "outgoing"
        else (EntityLinkORM.target_id, EntityLinkORM.source_id)
    )
    stmt = select(EntityLinkORM).where(own == entity_id).order_by(EntityLinkORM.link_type, peer).limit(limit + 1)
    if link_type is not None:
        stmt = stmt.where(EntityLinkORM.link_type == _normalize_link_type(link_type))
    if peer_id is not None:
        stmt = stmt.where(peer == peer_id)
    if after is not None:
        stmt = stmt.where(tuple_(EntityLinkORM.link_type, peer) > tuple_(*after))
        # Inside the cursor's own type the row comparison alone is filtered per index entry,
        # so a page would cost as much as the walk is deep; this starts the scan at the position.
        if link_type is not None and after[0] == _normalize_link_type(link_type):
            stmt = stmt.where(peer > after[1])
    rows = (await db.execute(stmt)).scalars().all()
    page = rows[:limit]
    last = page[-1] if len(rows) > limit else None
    items = [link_from_orm(orm) for orm in page]
    scope = access.scope(Right.METADATA_READ)
    if direction == "incoming" and scope is not None:
        sources = select(DataEntityORM.id).where(DataEntityORM.id.in_({link.source_id for link in items}))
        readable = set((await db.execute(restrict(sources, scope))).scalars())
        items = [link if link.source_id in readable else link.model_copy(update={"properties": {}}) for link in items]
    return EntityLinkPage(
        items=items,
        next_cursor=_encode_cursor(last.link_type, getattr(last, peer.key)) if last else None,
    )


@router.get("/{entity_id}/links/counts", response_model=EntityLinkCounts, summary="Count an entity's links per type")
async def count_links(
    entity_id: UUID, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> EntityLinkCounts:
    await require_entity_access(db, access, entity_id)
    # One statement, so both directions and the existence check share one snapshot.
    outgoing = literal("outgoing").label("direction")
    links = union_all(
        select(outgoing, EntityLinkORM.link_type).where(EntityLinkORM.source_id == entity_id),
        select(literal("incoming"), EntityLinkORM.link_type).where(EntityLinkORM.target_id == entity_id),
    ).subquery()
    rows = (
        await db.execute(
            select(links.c.direction, links.c.link_type, func.count(links.c.link_type))
            .select_from(DataEntityORM)
            .outerjoin(links, true())
            .where(DataEntityORM.id == entity_id)
            .group_by(links.c.direction, links.c.link_type)
        )
    ).all()
    if not rows:
        raise HTTPException(status_code=404, detail="Entity not found")
    counts = EntityLinkCounts()
    for direction, link_type, count in rows:
        if direction is not None:
            getattr(counts, direction)[link_type] = count
    return counts
