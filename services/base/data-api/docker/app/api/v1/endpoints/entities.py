from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from app.auth import Access, get_access, home_project, require_entity_access, restrict, stamp_new_entity
from app.db.models import DataEntityORM, EntityLinkORM
from app.db.session import AsyncSessionLocal, get_async_db
from app.models.domain import METADATA_KEY_MAX_LENGTH, DataEntity
from app.models.events import EventAction
from app.models.query import EnsureEntityRequest, EnsureEntityResponse
from app.services.entity_query import QueryTranslationError, find_one_matching
from app.services.entity_repository import (
    entities_from_orms,
    entity_to_orm,
    fetch_entity_page,
    resolve_entity_cursor,
)
from data_api_auth import Right
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, distinct, func, or_, select, tuple_
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .helpers import (
    StrictJSONRoute,
    artifact_files,
    broadcast_entity_event,
    commit_and_return_entity,
    delete_artifact_files,
    lock_entity,
    pg_sqlstate,
    require_entity,
    require_entity_response,
    validate_metadata_entries,
)

# SSI predicate locks are page-grained, so ensure callers with unrelated identities abort
# each other too. Up to 10 attempts; before retry n a random pause of 0 to 10 ms * 2**n
# (the first at most 20 ms, all nine together at most about 10 s).
_ENSURE_MAX_ATTEMPTS = 10
_ENSURE_BACKOFF_BASE_S = 0.01

# Postgres SQLSTATEs that mean "the transaction was aborted, retry it":
# 40001 serialization_failure (SSI), 40P01 deadlock_detected.
_SERIALIZATION_SQLSTATES = {"40001", "40P01"}

router = APIRouter(prefix="/entities", tags=["entities"], route_class=StrictJSONRoute)


class EntityListResponse(BaseModel):
    items: list[UUID]
    next_cursor: UUID | None = Field(
        None,
        description="Pass this cursor to fetch the next page of IDs",
    )


class EntityRecordPage(BaseModel):
    items: list[DataEntity]
    next_cursor: UUID | None = Field(
        None,
        description="Pass this cursor to fetch the next page of entity records",
    )


def _reject_duplicate_metadata_keys(entity: DataEntity) -> None:
    counts: dict[str, int] = {}
    for entry in entity.metadata:
        counts[entry.key] = counts.get(entry.key, 0) + 1
    duplicates = sorted(key for key, count in counts.items() if count > 1)
    if duplicates:
        raise HTTPException(status_code=400, detail=f"Duplicate metadata keys: {', '.join(duplicates)}")


@router.post("", response_model=DataEntity, summary="Create a data entity")
async def create_entity(
    entity: DataEntity, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> DataEntity:
    """The entity's project is its ``permissions`` entry's, or else the Project header's; it needs metadata write there."""
    _reject_duplicate_metadata_keys(entity)
    project = stamp_new_entity(entity, access)
    await validate_metadata_entries(db, entity.metadata)
    db.add(entity_to_orm(entity))
    try:
        result = await commit_and_return_entity(db, entity.id)
    except IntegrityError as exc:
        # Duplicate keys are rejected above, so only the primary key can collide; it
        # decides atomically, also between two concurrent creates of one id.
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Entity {entity.id} already exists") from exc
    await broadcast_entity_event(EventAction.CREATED, result, project)
    return result


@router.post(
    "/ensure",
    response_model=EnsureEntityResponse,
    summary="Atomically get-or-create an entity matching a query",
)
async def ensure_entity(request: EnsureEntityRequest, access: Access = Depends(get_access)) -> EnsureEntityResponse:
    """Return the entity matching ``where`` in ``entity``'s project, or create ``entity`` if none matches.

    ``entity`` gets its project as on create; ensure needs metadata read and write there, as it may
    return a match.

    Atomic among concurrent callers: the find-then-create runs in a SERIALIZABLE
    transaction, so Postgres SSI predicate-locks the "no match" read and aborts
    one of two racing first-time creators with a serialization failure; the loser
    retries and its fresh snapshot now sees the winner, returning it with
    ``created=False``. Generic — the ``where`` query alone defines identity, so
    no unique column is needed on ``data_entities`` (unlike entity_links).

    The caller must pass an ``entity`` that itself satisfies ``where``; otherwise
    every call finds "no match" and creates another row → unbounded duplicates.

    NOTE: this serializes concurrent ``/entities/ensure`` callers only. A plain
    ``POST /entities`` that races in and creates a matching row is not covered.
    """
    _reject_duplicate_metadata_keys(request.entity)
    project = stamp_new_entity(request.entity, access)
    access.require(Right.METADATA_READ, project)
    scope = frozenset({project})
    # Outside the SERIALIZABLE transaction: the schema reads take no predicate locks.
    async with AsyncSessionLocal() as db:
        await validate_metadata_entries(db, request.entity.metadata)
    last_exc: DBAPIError | None = None
    for attempt in range(_ENSURE_MAX_ATTEMPTS):
        if attempt:
            await asyncio.sleep(random.uniform(0, _ENSURE_BACKOFF_BASE_S * 2**attempt))
        async with AsyncSessionLocal() as db:
            # Per-transaction isolation; the rest of the app stays READ COMMITTED.
            await db.connection(execution_options={"isolation_level": "SERIALIZABLE"})
            try:
                try:
                    match = await find_one_matching(db, request.where, scope)
                except (QueryTranslationError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

                if match is not None:
                    return EnsureEntityResponse(created=False, entity=match)

                db.add(entity_to_orm(request.entity))
                await db.commit()
            except DBAPIError as exc:
                await db.rollback()
                # SSI aborts the lookup as well as the commit.
                if pg_sqlstate(exc) in _SERIALIZATION_SQLSTATES:
                    last_exc = exc
                    continue  # retry: the winning row is now visible
                if isinstance(exc, IntegrityError):
                    # Almost always the caller reusing an existing entity id; the
                    # query-based contract expects a fresh id per attempt.
                    raise HTTPException(
                        status_code=409,
                        detail="Entity id already exists; supply a fresh id for ensure",
                    ) from exc
                raise

            created = await require_entity_response(db, request.entity.id)
        await broadcast_entity_event(EventAction.CREATED, created, project)
        return EnsureEntityResponse(created=True, entity=created)

    # Retries exhausted under sustained contention: one last read for the winner.
    async with AsyncSessionLocal() as db:
        match = await find_one_matching(db, request.where, scope)
    if match is not None:
        return EnsureEntityResponse(created=False, entity=match)
    raise HTTPException(
        status_code=503,
        detail="Could not ensure entity under contention; retry",
    ) from last_exc


@router.get("", response_model=EntityListResponse, summary="List entity IDs with pagination")
async def list_entities(
    limit: int = Query(100, ge=1, le=10000),
    cursor: UUID | None = Query(None, description="Return entities created after the entity with this ID"),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> EntityListResponse:
    scope = access.scope(Right.METADATA_READ)
    stmt = restrict(
        select(DataEntityORM.id, DataEntityORM.created_at)
        .order_by(DataEntityORM.created_at, DataEntityORM.id)
        .limit(limit + 1),
        scope,
    )
    if cursor:
        try:
            created_at, entity_id = await resolve_entity_cursor(db, cursor, scope)
        except ValueError as exc:  # pragma: no cover - defensive
            raise HTTPException(status_code=400, detail="Invalid cursor") from exc
        stmt = stmt.where(tuple_(DataEntityORM.created_at, DataEntityORM.id) > tuple_(created_at, entity_id))
    result = await db.execute(stmt)
    rows = result.all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [row[0] for row in page_rows]
    next_cursor = items[-1] if has_more and items else None
    return EntityListResponse(items=items, next_cursor=next_cursor)


@router.get(
    "/index/full",
    response_class=StreamingResponse,
    summary="Stream the full ordered list of entity IDs",
    description="Efficiently load large catalogs by streaming the entire ID index as JSON without cursor round-trips.",
)
async def stream_entity_index(
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> StreamingResponse:
    scope = access.scope(Right.METADATA_READ)
    total_count_stmt = restrict(select(func.count(DataEntityORM.id)), scope)
    total_count_result = await db.execute(total_count_stmt)
    total_count = int(total_count_result.scalar() or 0)

    stmt = restrict(
        select(DataEntityORM.id)
        .order_by(DataEntityORM.created_at, DataEntityORM.id)
        .execution_options(stream_results=True),
        scope,
    )

    async def iterator() -> AsyncIterator[bytes]:
        yield b'{"total_count":' + str(total_count).encode() + b',"items":['
        first = True
        async with AsyncSessionLocal() as stream_session:
            result = await stream_session.stream(stmt)
            try:
                async for entity_id in result.scalars():
                    prefix = b"" if first else b","
                    first = False
                    yield prefix + f'"{entity_id}"'.encode()
            finally:
                await result.close()
        yield b'],"next_cursor":null}'

    return StreamingResponse(iterator(), media_type="application/json")


@router.get(
    "/records",
    response_model=EntityRecordPage,
    summary="List full entity records with pagination",
)
async def list_entity_records(
    limit: int = Query(50, ge=1, le=10000),
    cursor: UUID | None = Query(None, description="Return entities created after the entity with this ID"),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> EntityRecordPage:
    try:
        entity_orms = await fetch_entity_page(db, cursor=cursor, limit=limit, scope=access.scope(Right.METADATA_READ))
    except ValueError as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    has_more = len(entity_orms) > limit
    page_orms = entity_orms[:limit]
    items = entities_from_orms(page_orms)
    next_cursor = items[-1].id if has_more and items else None
    return EntityRecordPage(items=items, next_cursor=next_cursor)


@router.get("/{entity_id}", response_model=DataEntity, summary="Get a data entity by ID")
async def get_entity(
    entity_id: UUID,
    metadata_keys: Annotated[
        list[Annotated[str, Field(max_length=METADATA_KEY_MAX_LENGTH)]] | None,
        Query(description="Return only the metadata entries with these keys; repeat it for several. Omitted: all."),
    ] = None,
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> DataEntity:
    await require_entity_access(db, access, entity_id)
    return await require_entity_response(db, entity_id, metadata_keys)


@router.delete("/{entity_id}", status_code=204, summary="Delete a data entity")
async def delete_entity(
    entity_id: UUID, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> Response:
    await lock_entity(db, entity_id)
    project = await require_entity_access(db, access, entity_id, Right.METADATA_WRITE)
    entity = await require_entity(db, entity_id)
    files = artifact_files(entity)
    # The delete cascades to the entity's links; deletes that meet shared links in different orders deadlock.
    # So every delete locks them here in one order, after the entity's row: a link to or from the entity
    # added from then on waits for this delete, and none escapes the order.
    await db.execute(select(DataEntityORM.id).where(DataEntityORM.id == entity_id).with_for_update())
    # Readers of a link's other end see it vanish, without a link event: the delete goes to their projects too.
    peer = case((EntityLinkORM.source_id == entity_id, EntityLinkORM.target_id), else_=EntityLinkORM.source_id)
    links = select(peer.label("peer")).where(
        or_(EntityLinkORM.source_id == entity_id, EntityLinkORM.target_id == entity_id)
    )
    locked = links.order_by(EntityLinkORM.id).with_for_update().subquery()
    peers = await db.scalar(select(func.array_agg(distinct(home_project(locked.c.peer)))).select_from(locked)) or []
    await db.delete(entity)
    await db.commit()
    delete_artifact_files(files)
    await broadcast_entity_event(EventAction.DELETED, entity_id, project, *peers)
    return Response(status_code=204)
