from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, List, Tuple
from uuid import UUID

from app.auth import restrict
from app.db.models import (
    ArtifactORM,
    DataEntityORM,
    EntityLinkORM,
    MetadataEntryORM,
)
from app.models.domain import (
    Artifact,
    DataEntity,
    EntityLink,
    MetadataEntry,
)
from app.services.artifact_store import new_stored_name
from sqlalchemy import Select, String, any_, bindparam, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload


def _entity_select(metadata_keys: list[str] | None = None) -> Select[tuple[DataEntityORM]]:
    """``metadata_keys``: load only the metadata entries with these keys; None loads all of them."""
    # The session takes a partial collection for the whole one, and no later load refreshes it: only reads whose
    # session then neither writes nor loads the entity again may pass keys. A request's dependencies share its
    # session, so one that needs the entity there must read what it needs with a column query.
    if metadata_keys is not None and len(metadata_keys) == 0:
        metadata = noload(DataEntityORM.metadata_entries)
    else:
        entries = DataEntityORM.metadata_entries
        if metadata_keys is not None:
            # One array parameter: asyncpg takes at most 32767 per statement, the parent ids included.
            keys = bindparam("metadata_keys", metadata_keys, ARRAY(String))
            entries = entries.and_(MetadataEntryORM.key == any_(keys))
        metadata = selectinload(entries).selectinload(MetadataEntryORM.artifacts)
    return select(DataEntityORM).options(metadata)


async def fetch_entity_orm(
    session: AsyncSession, entity_id: UUID, metadata_keys: list[str] | None = None
) -> DataEntityORM | None:
    stmt = _entity_select(metadata_keys).where(DataEntityORM.id == entity_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def fetch_all_entity_orms(session: AsyncSession) -> List[DataEntityORM]:
    result = await session.execute(_entity_select())
    return result.scalars().unique().all()


def _creation_order() -> tuple[Any, Any]:
    return (DataEntityORM.created_at, DataEntityORM.id)


async def _cursor_tuple(session: AsyncSession, entity_id: UUID, scope: frozenset[UUID] | None) -> Tuple[datetime, UUID]:
    # Scoped, so a cursor cannot tell an unreadable entity from an unknown one.
    stmt = restrict(select(DataEntityORM.created_at, DataEntityORM.id).where(DataEntityORM.id == entity_id), scope)
    result = await session.execute(stmt)
    row = result.one_or_none()
    if row is None:
        raise ValueError("Cursor ID not found")
    created_at, entity_id = row
    return created_at, entity_id


async def resolve_entity_cursor(
    session: AsyncSession, entity_id: UUID, scope: frozenset[UUID] | None
) -> Tuple[datetime, UUID]:
    return await _cursor_tuple(session, entity_id, scope)


async def fetch_entity_page(
    session: AsyncSession,
    *,
    cursor: UUID | None,
    limit: int,
    scope: frozenset[UUID] | None,
) -> List[DataEntityORM]:
    stmt = restrict(_entity_select().order_by(*_creation_order()).limit(limit + 1), scope)
    if cursor:
        created_at, entity_id = await _cursor_tuple(session, cursor, scope)
        stmt = stmt.where(tuple_(DataEntityORM.created_at, DataEntityORM.id) > tuple_(created_at, entity_id))
    result = await session.execute(stmt)
    return result.scalars().unique().all()


def artifact_from_orm(orm: ArtifactORM) -> Artifact:
    return Artifact(
        id=orm.artifact_id,
        filename=orm.filename,
        content_type=orm.content_type,
        size_bytes=orm.size_bytes,
    )


def artifact_to_orm(artifact: Artifact) -> ArtifactORM:
    return ArtifactORM(
        artifact_id=artifact.id,
        filename=artifact.filename,
        content_type=artifact.content_type,
        size_bytes=artifact.size_bytes,
        # Also before its first upload: a name derived from the id could be an old file's.
        stored_name=new_stored_name(),
    )


def metadata_entry_from_orm(orm: MetadataEntryORM) -> MetadataEntry:
    return MetadataEntry(
        key=orm.key,
        data=orm.data or {},
        artifacts=[artifact_from_orm(a) for a in orm.artifacts],
    )


def metadata_entry_to_orm(entry: MetadataEntry) -> MetadataEntryORM:
    return MetadataEntryORM(
        key=entry.key,
        data=entry.data or {},
        artifacts=[artifact_to_orm(a) for a in entry.artifacts],
    )


def link_from_orm(orm: EntityLinkORM) -> EntityLink:
    return EntityLink(
        id=orm.id,
        source_id=orm.source_id,
        target_id=orm.target_id,
        link_type=orm.link_type,
        properties=dict(orm.properties or {}),
        created_at=orm.created_at,
    )


def entity_from_orm(orm: DataEntityORM) -> DataEntity:
    return DataEntity(
        id=orm.id,
        alternative_identifiers=orm.alternative_identifiers,
        created_at=orm.created_at,
        # Sorted here, not in the load: a write's response reuses the collection in append order.
        metadata=[metadata_entry_from_orm(m) for m in sorted(orm.metadata_entries, key=lambda m: m.key)],
    )


def entity_to_orm(entity: DataEntity) -> DataEntityORM:
    orm = DataEntityORM(
        id=entity.id,
        alternative_identifiers=entity.alternative_identifiers,
        metadata_entries=[metadata_entry_to_orm(entry) for entry in entity.metadata],
    )
    if entity.created_at is not None:
        orm.created_at = entity.created_at
    return orm


def entities_from_orms(orms: Iterable[DataEntityORM]) -> List[DataEntity]:
    return [entity_from_orm(orm) for orm in orms]
