from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from typing import Any, Callable
from uuid import UUID

from app.db.models import DataEntityORM, MetadataSchemaORM
from app.models.domain import DataEntity, EntityLink, MetadataEntry
from app.models.events import EventAction, EventMessage, EventResource
from app.services.artifact_store import (
    UnsafeArtifactPath,
    artifact_file_name,
    check_artifact_name,
    get_artifact_store,
)
from app.services.entity_repository import entity_from_orm, fetch_entity_orm
from app.services.event_bus import get_event_bus
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from jsonschema import Draft7Validator, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"

# Postgres text and jsonb cannot hold NUL: a text value carrying one fails with 22021, a jsonb
# "\u0000" with 22P05. All text the service sends comes from the request or from the database,
# which holds no NUL, so in a UTF-8 database these always mean a NUL in the request.
_NUL_SQLSTATES = {"22021", "22P05"}

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# Answers wrap stored JSON in a few levels of their own, and pydantic stops serializing at about
# 255: data nested deeper than that is stored, then turns every answer that includes it into a 500.
_MAX_JSON_DEPTH = 100


def pg_sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


async def nul_in_request_handler(request: Request, exc: DBAPIError) -> JSONResponse:
    if pg_sqlstate(exc) not in _NUL_SQLSTATES:
        raise exc
    return JSONResponse(status_code=400, content={"detail": "Text must not contain NUL (\\u0000) characters"})


async def unsafe_artifact_path_handler(request: Request, exc: UnsafeArtifactPath) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def _finite_float(text: str) -> float:
    # Also parses the NaN and Infinity constants; a literal like 1e400 overflows to infinity.
    number = float(text)
    if not math.isfinite(number):
        raise HTTPException(
            status_code=400, detail="Numbers must be finite; NaN, Infinity and values beyond ±1.8e308 are refused"
        )
    return number


def _refuse_unusable_json(value: Any, depth: int = 0) -> None:
    """``depth`` counts the objects and arrays around ``value``."""
    if isinstance(value, str):
        if not value.isascii() and _LONE_SURROGATE.search(value) is not None:
            raise HTTPException(
                status_code=400, detail="JSON strings must not contain unpaired surrogates such as \\ud800"
            )
        return
    if not isinstance(value, (dict, list)):
        return
    if depth == _MAX_JSON_DEPTH:
        raise HTTPException(status_code=400, detail=f"JSON nested deeper than {_MAX_JSON_DEPTH} levels is refused")
    for item in [*value, *value.values()] if isinstance(value, dict) else value:
        _refuse_unusable_json(item, depth + 1)


class _StrictJSONRequest(Request):
    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            value = json.loads(await self.body(), parse_float=_finite_float, parse_constant=_finite_float)
            _refuse_unusable_json(value)
            self._json = value
        return self._json


class StrictJSONRoute(APIRoute):
    """Refuses request JSON that Python's parser accepts but nothing downstream can handle.

    Non-finite numbers and unpaired surrogates fail in Postgres, and even in the 422 that echoes them;
    data nested too deep is stored, then fails every answer that includes it.
    """

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def strict_handler(request: Request) -> Response:
            return await handler(_StrictJSONRequest(request.scope, request.receive))

        return strict_handler


async def lock_entity(db: AsyncSession, entity_id: UUID) -> None:
    """Waits until no other request writes the entity's metadata entries or artifacts,
    or deletes it, and keeps them waiting until this transaction ends.

    Taken before the entity is read: each statement reads what was committed when it started, so the request
    reads what the writer before it committed, and two writes of one entity cannot deadlock each other.
    Writes of other entities do not wait, unless the 64-bit hashes of the ids match; nor does the lock order
    them, so writes of two entities that share rows (their links) can still deadlock.
    """
    # Hashed, not cut: clients choose entity ids, and ids that share half their bits must not share a lock.
    key = int.from_bytes(hashlib.blake2b(entity_id.bytes, digest_size=8).digest(), "big", signed=True)
    await db.execute(select(func.pg_advisory_xact_lock(key)))


async def require_entity(db: AsyncSession, entity_id: UUID) -> DataEntityORM:
    entity = await fetch_entity_orm(db, entity_id)
    if entity is None:
        raise HTTPException(status_code=404, detail="Entity not found")
    return entity


async def require_entity_response(
    db: AsyncSession, entity_id: UUID, metadata_keys: list[str] | None = None
) -> DataEntity:
    entity = await fetch_entity_orm(db, entity_id, metadata_keys)
    if entity is None:
        raise HTTPException(status_code=404, detail="Entity not found")
    return entity_from_orm(entity)


async def commit_and_return_entity(db: AsyncSession, entity_id: UUID) -> DataEntity:
    await db.commit()
    return await require_entity_response(db, entity_id)


async def flush_metadata_write(db: AsyncSession, entity_id: UUID, key: str) -> None:
    """Flush a write that may insert the entity's ``key`` entry or an artifact of it;
    a concurrent writer of the key or a concurrent delete makes it fail, if it skipped ``lock_entity``."""
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if pg_sqlstate(exc) == UNIQUE_VIOLATION:
            raise HTTPException(
                status_code=409, detail=f"Metadata key '{key}' was written concurrently; retry"
            ) from exc
        if pg_sqlstate(exc) == FOREIGN_KEY_VIOLATION:
            # An entity delete also removes the entry, so the failing key cannot tell it from
            # an entry delete or replace; the committed delete is visible after the rollback.
            if await db.scalar(select(DataEntityORM.id).where(DataEntityORM.id == entity_id)) is None:
                raise HTTPException(status_code=404, detail="Entity not found") from exc
            raise HTTPException(
                status_code=409, detail=f"Metadata key '{key}' was deleted or replaced concurrently; retry"
            ) from exc
        raise


async def commit_metadata_write(db: AsyncSession, entity_id: UUID, key: str) -> DataEntity:
    await flush_metadata_write(db, entity_id, key)
    return await commit_and_return_entity(db, entity_id)


async def get_metadata_schema_optional(db: AsyncSession, key: str) -> MetadataSchemaORM | None:
    stmt = select(MetadataSchemaORM).where(MetadataSchemaORM.key == key)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_metadata_schema(db: AsyncSession, key: str) -> MetadataSchemaORM:
    schema = await get_metadata_schema_optional(db, key)
    if schema is None:
        raise HTTPException(status_code=400, detail="Metadata schema not registered for key")
    return schema


async def validate_metadata_entries(db: AsyncSession, entries: list[MetadataEntry]) -> None:
    for entry in entries:
        schema = await get_metadata_schema_optional(db, entry.key)
        if schema is None:
            raise HTTPException(status_code=400, detail=f"Metadata schema not registered for key '{entry.key}'")
        try:
            Draft7Validator(schema.schema).validate(entry.data)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"Metadata entry '{entry.key}' violates schema: {exc.message}"
            ) from exc
        for artifact in entry.artifacts:
            check_artifact_name(artifact.id)


def _broadcast_event(
    resource: EventResource, action: EventAction, projects: tuple[str | UUID | None, ...] = (), **data: Any
) -> None:
    bus = get_event_bus()
    event = EventMessage.build(resource, action, projects, **data)

    async def _send() -> None:
        try:
            await bus.broadcast(event)
        except Exception:  # pragma: no cover - defensive log
            logger.exception("Failed to broadcast event")

    asyncio.create_task(_send())


async def broadcast_entity_event(action: EventAction, entity: DataEntity | UUID, *projects: str | UUID | None) -> None:
    """``projects``: the entity's, as it was before a delete; a move adds the one it left."""
    entity_id = entity.id if isinstance(entity, DataEntity) else entity
    _broadcast_event(EventResource.DATA_ENTITY, action, projects, id=str(entity_id))


async def broadcast_metadata_key_event(action: EventAction, key: str, schema: dict | None = None) -> None:
    payload: dict[str, Any] = {"key": key}
    if schema is not None:
        payload["schema"] = schema
    _broadcast_event(EventResource.METADATA_KEY, action, **payload)


async def broadcast_link_event(action: EventAction, link: EntityLink, *projects: str | UUID | None) -> None:
    """``projects``: those of both ends, as readers of either see the link."""
    _broadcast_event(
        EventResource.LINK,
        action,
        projects,
        id=str(link.id),
        source_id=str(link.source_id),
        target_id=str(link.target_id),
        link_type=link.link_type,
    )


def artifact_files(entity: DataEntityORM) -> set[tuple[str, str, str]]:
    """The store's (entity, key, file name) of every file the entity's artifacts point at, whether it exists or not.

    Names, not artifacts: two keys or ids that differ only in '/' and '_' share the folder or file of an
    artifact uploaded before stored names.
    """
    store = get_artifact_store()
    files = set()
    for entry in entity.metadata_entries:
        for artifact in entry.artifacts:
            try:
                name = artifact_file_name(artifact.artifact_id, artifact.stored_name)
            except UnsafeArtifactPath:
                continue  # an edited record, pointing at no file the service touches
            files.add(store.normalize_components(str(entity.id), entry.key, name))
    return files


def delete_artifact_files(files: set[tuple[str, str, str]]) -> None:
    """Deletes exactly these files and the folders they leave empty, never a folder with what it holds:
    an upload may be writing into it."""
    store = get_artifact_store()
    for entity_id, key, name in files:
        try:
            store.delete_artifact(entity_id, key, name)
        except UnsafeArtifactPath:
            pass  # such a name never had a file of its own
        except Exception:  # pragma: no cover - filesystem best effort; prune takes what is left
            logger.warning("Failed to delete artifact file %s of entity %s key %s", name, entity_id, key, exc_info=True)


async def validate_no_cycle(db: AsyncSession, source_id: UUID, target_id: UUID, link_type: str) -> None:
    """Reject links that would close a cycle for the given link type.

    Walks forward from `target_id` along outgoing edges of the same link type;
    if `source_id` appears in that set, adding (source -> target) would create
    a cycle.
    """

    _MAX_CYCLE_WALK_DEPTH = 64

    if source_id == target_id:
        raise HTTPException(status_code=400, detail="Entity cannot link to itself")
    cte = text("""
        WITH RECURSIVE descendants(id, depth) AS (
            SELECT target_id, 1
              FROM entity_links
                            WHERE source_id = :target AND link_type = :link_type
            UNION
            SELECT el.target_id, d.depth + 1
              FROM entity_links el
              JOIN descendants d ON el.source_id = d.id
                            WHERE el.link_type = :link_type AND d.depth < :max_depth
        )
        SELECT 1 FROM descendants WHERE id = :source LIMIT 1
        """)
    result = await db.execute(
        cte,
        {
            "target": target_id,
            "source": source_id,
            "link_type": link_type,
            "max_depth": _MAX_CYCLE_WALK_DEPTH,
        },
    )
    if result.first() is not None:
        raise HTTPException(status_code=400, detail="Link would create a cycle")
