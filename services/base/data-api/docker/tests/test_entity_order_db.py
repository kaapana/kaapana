"""Artifacts are listed in insertion order by every answer, whatever order Postgres stores them in.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import entities, metadata, queries
from app.db.models import DataEntityORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.models.query import QueryRequest
from app.services.entity_query import find_one_matching
from app.services.entity_repository import entity_from_orm, fetch_entity_page
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the order tests",
)

ARTIFACTS = ["c", "a", "b"]

# Postgres returns rows in storage order. Rewriting the first row moves it behind the others, as updates and
# reused space do in a busy table.
_MOVE_FIRST_BEHIND = """
WITH first AS (DELETE FROM {table} WHERE id = (SELECT min(id) FROM {table} WHERE {owner} = :owner) RETURNING *)
INSERT INTO {table} SELECT * FROM first
"""


@pytest_asyncio.fixture
async def ctx():
    """Session factory, an entity whose key's artifacts c, a, b were written in that order but are stored first
    one last, a cursor just before it, the key and a second registered key; removed afterwards."""
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    before = datetime(800, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=uuid4().int % 10**9)
    cursor, entity_id, key, other = uuid4(), uuid4(), f"t-{uuid4().hex[:8]}", f"t-{uuid4().hex[:8]}"
    async with factory() as session:
        session.add_all(
            [
                MetadataSchemaORM(key=key, schema={}),
                MetadataSchemaORM(key=other, schema={}),
                DataEntityORM(id=cursor, created_at=before),
                DataEntityORM(id=entity_id, created_at=before + timedelta(microseconds=1)),
            ]
        )
        await session.commit()
    async with factory() as db:
        entry = MetadataEntry(key=key, data={}, artifacts=[{"id": a} for a in ARTIFACTS])
        await metadata.attach_metadata(entity_id, entry, access=ADMIN, db=db)
    async with factory() as session:
        owner_id = await session.scalar(
            text("SELECT id FROM metadata_entries WHERE entity_id = :e AND key = :k"), {"e": entity_id, "k": key}
        )
        await session.execute(
            text(_MOVE_FIRST_BEHIND.format(table="artifacts", owner="metadata_entry_id")), {"owner": owner_id}
        )
        await session.commit()
    yield factory, entity_id, cursor, key, other
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id.in_([cursor, entity_id])))
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key.in_([key, other])))
        await session.commit()
    await engine.dispose()


def _artifact_order(entity, key) -> list[str]:
    [entry] = [m for m in entity.metadata if m.key == key]
    return [a.id for a in entry.artifacts]


@pytest.mark.asyncio
async def test_every_answer_lists_artifacts_in_insertion_order(ctx) -> None:
    factory, entity_id, cursor, key, other = ctx
    by_id = {"type": "filter", "field": "id", "op": "eq", "value": str(entity_id)}
    answers = []
    for _ in range(3):
        async with factory() as db:
            answers.append(await entities.get_entity(entity_id, access=ADMIN, db=db))
        async with factory() as db:
            answers.append(entity_from_orm((await fetch_entity_page(db, cursor=cursor, limit=1, scope=None))[0]))
        async with factory() as db:
            answers.append((await queries.query_entities(QueryRequest(where=by_id), access=ADMIN, db=db)).results[0])
        async with factory() as db:
            answers.append(await find_one_matching(db, QueryRequest(where=by_id).where, None))
    async with factory() as db:
        answers.append(
            await metadata.attach_metadata(entity_id, MetadataEntry(key=other, data={}), access=ADMIN, db=db)
        )

    assert [_artifact_order(answer, key) for answer in answers] == [ARTIFACTS] * len(answers)
