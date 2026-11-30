"""Reading or deleting an entity never loads its links; clients page them through ``/entities/{id}/links``.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import contextlib
import os
from uuid import UUID, uuid4

import pytest
import tokens
from app.api.v1.endpoints import entities, helpers
from app.models.domain import DataEntity
from app.models.events import EventAction, EventResource
from app.models.query import QueryRequest
from app.services.entity_query import execute_entity_query, find_one_matching
from app.services.entity_repository import entity_from_orm, fetch_entity_orm, fetch_entity_page
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the entity read tests",
)

# Created first of all entities, so the first records page holds it.
_SEED_HUB = (
    "INSERT INTO data_entities (id, created_at) VALUES (:hub, '1000-01-01T00:00:00Z')",
    """WITH peers AS (INSERT INTO data_entities (id) SELECT gen_random_uuid() FROM generate_series(1, 5000) RETURNING id)
    INSERT INTO entity_links (source_id, target_id, link_type) SELECT CAST(:hub AS uuid), id, 'contains' FROM peers""",
    """WITH peers AS (INSERT INTO data_entities (id) SELECT gen_random_uuid() FROM generate_series(1, 5) RETURNING id)
    INSERT INTO entity_links (source_id, target_id, link_type) SELECT id, CAST(:hub AS uuid), 'contains' FROM peers""",
)


@contextlib.asynccontextmanager
async def _session_with_hub():
    """A session holding a hub with 5,000 outgoing and 5 incoming links, and the SQL sent after seeding.

    Everything runs in one transaction that is rolled back; a commit only releases a savepoint.
    """
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    statements: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql))
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
            try:
                hub = uuid4()
                for sql in _SEED_HUB:
                    await session.execute(text(sql), {"hub": hub})
                statements.clear()
                yield session, hub, statements
            finally:
                await session.close()
                await transaction.rollback()
    finally:
        await engine.dispose()


def _by_id(entity_id: UUID) -> dict:
    return {"type": "filter", "field": "id", "op": "eq", "value": str(entity_id)}


async def _get(session: AsyncSession, hub: UUID) -> DataEntity:
    return entity_from_orm(await fetch_entity_orm(session, hub))


async def _records_page(session: AsyncSession, hub: UUID) -> DataEntity:
    return entity_from_orm((await fetch_entity_page(session, cursor=None, limit=1, scope=None))[0])


async def _query_page(session: AsyncSession, hub: UUID) -> DataEntity:
    results, _, _ = await execute_entity_query(session, QueryRequest(where=_by_id(hub)), None)
    return results[0]


async def _ensure_match(session: AsyncSession, hub: UUID) -> DataEntity:
    return await find_one_matching(session, QueryRequest(where=_by_id(hub)).where, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _records_page, _query_page, _ensure_match], ids=lambda read: read.__name__)
async def test_reading_a_hub_loads_none_of_its_links(read) -> None:
    async with _session_with_hub() as (session, hub, statements):
        entity = await read(session, hub)

    assert entity.id == hub
    assert [sql for sql in statements if "entity_links" in sql] == []
    assert len(entity.model_dump_json()) < 1000


@pytest.mark.asyncio
async def test_deleting_a_hub_cascades_its_links_in_the_database_and_broadcasts_the_entity(monkeypatch) -> None:
    events = []
    monkeypatch.setattr(
        helpers, "_broadcast_event", lambda resource, action, projects, **data: events.append((resource, action, data))
    )
    monkeypatch.setattr(entities, "delete_artifact_files", lambda files: None)

    async with _session_with_hub() as (session, hub, statements):
        await entities.delete_entity(hub, access=ADMIN, db=session)
        sent = list(statements)
        left = await session.scalar(
            text("SELECT count(*) FROM entity_links WHERE source_id = :hub OR target_id = :hub"), {"hub": hub}
        )

    # One statement locks the links (it answers their other ends' projects); the database deletes them.
    [locks] = [sql for sql in sent if "entity_links" in sql]
    assert locks.startswith("SELECT array_agg(DISTINCT") and "FOR UPDATE" in locks
    assert left == 0
    assert events == [(EventResource.DATA_ENTITY, EventAction.DELETED, {"id": str(hub)})]
