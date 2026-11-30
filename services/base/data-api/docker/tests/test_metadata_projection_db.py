"""A read asked for some metadata keys loads only their entries from the database, and none for ``[]``.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import contextlib
import os
from uuid import UUID, uuid4

import pytest
import tokens
from app.api.v1.endpoints import entities, queries
from app.db.models import MetadataEntryORM
from app.models.domain import DataEntity
from app.models.query import QueryRequest
from app.services.entity_repository import entity_to_orm
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the metadata projection tests",
)

_THUMBNAIL = {"id": "thumbnail", "filename": "thumbnail.png", "content_type": "image/png", "size_bytes": 3}
_METADATA = [
    {"key": "permissions", "data": {"project": "p1", "owner": None}},
    {"key": "dicom-series", "data": {"modality": "CT"}, "artifacts": [_THUMBNAIL]},
    {"key": "segmentation", "data": {"label": "liver"}},
]


@contextlib.asynccontextmanager
async def _session_with_entities():
    """A session holding two entities that carry every entry of ``_METADATA``, and the SQL sent after seeding.

    The identity map starts empty, as in a request's session; everything is rolled back.
    """
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    statements: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql))
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            session = AsyncSession(bind=connection, expire_on_commit=False)
            try:
                seeded = [DataEntity.model_validate({"id": str(uuid4()), "metadata": _METADATA}) for _ in range(2)]
                session.add_all(entity_to_orm(entity) for entity in seeded)
                await session.flush()
                session.expunge_all()
                statements.clear()
                yield session, [entity.id for entity in seeded], statements
            finally:
                await session.close()
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _get(session: AsyncSession, ids: list[UUID], keys: list[str] | None) -> list[DataEntity]:
    return [await entities.get_entity(entity_id, metadata_keys=keys, access=ADMIN, db=session) for entity_id in ids]


async def _query(session: AsyncSession, ids: list[UUID], keys: list[str] | None) -> list[DataEntity]:
    where = {"type": "filter", "field": "id", "op": "in", "value": [str(entity_id) for entity_id in ids]}
    return (
        await queries.query_entities(QueryRequest(where=where, metadata_keys=keys), access=ADMIN, db=session)
    ).results


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _query], ids=lambda read: read.__name__)
@pytest.mark.parametrize(
    "keys, expected",
    [
        (None, ["dicom-series", "permissions", "segmentation"]),
        ([], []),
        (["permissions"], ["permissions"]),
        (["permissions", "dicom-series"], ["dicom-series", "permissions"]),
        (["unknown"], []),
        (["permissions", "unknown"], ["permissions"]),
    ],
)
async def test_a_read_returns_only_the_entries_of_the_given_keys(read, keys, expected) -> None:
    async with _session_with_entities() as (session, ids, _):
        results = await read(session, ids, keys)

    assert sorted(entity.id for entity in results) == sorted(ids)
    for entity in results:
        assert [entry.key for entry in entity.metadata] == expected
        for entry in entity.metadata:
            assert [artifact.id for artifact in entry.artifacts] == (
                ["thumbnail"] if entry.key == "dicom-series" else []
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _query], ids=lambda read: read.__name__)
@pytest.mark.parametrize(
    "keys",
    # More keys than asyncpg's 32767 parameters per statement: they must travel as one.
    [["permissions"], ["permissions", *(f"unknown-{i}" for i in range(40000))]],
    ids=["one-key", "40001-keys"],
)
async def test_the_database_leaves_out_the_other_entries(read, keys) -> None:
    loaded: list[str] = []

    def on_load(entry: MetadataEntryORM, _context) -> None:
        loaded.append(entry.key)

    event.listen(MetadataEntryORM, "load", on_load)
    try:
        async with _session_with_entities() as (session, ids, statements):
            await read(session, ids, keys)
    finally:
        event.remove(MetadataEntryORM, "load", on_load)

    assert loaded == ["permissions", "permissions"]
    entry_loads = [sql for sql in statements if "FROM metadata_entries" in sql]
    assert entry_loads and all("metadata_entries.key = ANY" in sql for sql in entry_loads)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _query], ids=lambda read: read.__name__)
async def test_no_keys_sends_no_metadata_query(read) -> None:
    async with _session_with_entities() as (session, ids, statements):
        await read(session, ids, [])

    assert statements
    # Only the access check may read metadata: the entity's project.
    reads = [
        sql for sql in statements if ("metadata_entries" in sql or "artifacts" in sql) and "->> 'project'" not in sql
    ]
    assert reads == []
