"""Concurrent registrations of one metadata schema key behave as if they ran one after another.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
import tokens
from app.api.v1.endpoints import metadata
from app.db.models import MetadataSchemaORM
from app.models.events import EventAction
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the schema registration tests",
)

_CONCURRENCY = 12


@pytest.mark.asyncio
async def test_concurrent_first_registrations_of_a_key_all_succeed(monkeypatch) -> None:
    events: list[EventAction] = []

    async def record(action, key, schema=None):
        events.append(action)

    monkeypatch.setattr(metadata, "broadcast_metadata_key_event", record)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    key = f"t-{uuid4().hex[:8]}"
    schemas = [{"type": "object", "title": f"v{i}"} for i in range(_CONCURRENCY)]

    async def register(schema: dict) -> dict:
        async with factory() as db:
            return await metadata.register_metadata_schema(key, schema, access=ADMIN, db=db)

    try:
        results = await asyncio.gather(*(register(schema) for schema in schemas), return_exceptions=True)
        async with factory() as db:
            stored = (await db.scalars(select(MetadataSchemaORM.schema).where(MetadataSchemaORM.key == key))).all()
    finally:
        async with factory() as db:
            await db.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key == key))
            await db.commit()
        await engine.dispose()

    assert results == [{"key": key, "schema": schema} for schema in schemas]
    assert sorted(events) == sorted([EventAction.CREATED] + [EventAction.UPDATED] * (_CONCURRENCY - 1))
    assert len(stored) == 1 and stored[0] in schemas
