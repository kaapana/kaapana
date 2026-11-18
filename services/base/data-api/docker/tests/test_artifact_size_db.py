"""An artifact of 2 GiB or more records its size.

Attach, create and ensure validate the size; an upload sets it from the stored file after
validation, so only the wider column keeps an upload of 2 GiB or more from failing its insert.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from app.models.domain import DataEntity
from app.services.entity_repository import entity_from_orm, entity_to_orm, fetch_entity_orm
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the artifact size test",
)


@pytest.mark.asyncio
async def test_a_size_beyond_32_bits_is_stored_and_read_back() -> None:
    size = 5 * 2**30
    entity = DataEntity.model_validate(
        {"id": str(uuid4()), "metadata": [{"key": "k", "data": {}, "artifacts": [{"id": "big", "size_bytes": size}]}]}
    )
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            session.add(entity_to_orm(entity))
            await session.flush()
            session.expunge_all()
            stored = entity_from_orm(await fetch_entity_orm(session, entity.id))
            await session.rollback()
    finally:
        await engine.dispose()
    assert stored.metadata[0].artifacts[0].size_bytes == size
