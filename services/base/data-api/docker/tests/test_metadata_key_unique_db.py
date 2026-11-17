"""One metadata entry per (entity, key), and the write paths that insert one.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import io
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from app.api.v1.endpoints import artifacts, helpers, metadata
from app.db.models import DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services.artifact_store import ArtifactStore
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the metadata write tests",
)


@pytest_asyncio.fixture
async def seeded(monkeypatch, tmp_path):
    """Session factory, a committed entity and a registered key; removed afterwards."""
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(helpers, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    entity_id, key = uuid4(), f"t-{uuid4().hex[:8]}"
    async with factory() as session:
        session.add_all([MetadataSchemaORM(key=key, schema={}), DataEntityORM(id=entity_id)])
        await session.commit()
    yield factory, entity_id, key
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id == entity_id))
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key == key))
        await session.commit()
    await engine.dispose()


async def _stored(factory, entity_id, key) -> list[dict]:
    async with factory() as session:
        stmt = select(MetadataEntryORM.data).where(MetadataEntryORM.entity_id == entity_id, MetadataEntryORM.key == key)
        return list((await session.scalars(stmt)).all())


def _commit_rival_entry_after_load(monkeypatch, module, factory, key) -> None:
    """A concurrent writer commits ``key`` between the endpoint's load and its commit."""
    load = module.require_entity

    async def load_then_rival(db, entity_id):
        entity = await load(db, entity_id)
        async with factory() as rival:
            rival.add(MetadataEntryORM(entity_id=entity_id, key=key, data={"rival": True}))
            await rival.commit()
        return entity

    monkeypatch.setattr(module, "require_entity", load_then_rival)


@pytest.mark.asyncio
async def test_second_entry_for_one_key_is_refused(seeded) -> None:
    factory, entity_id, key = seeded
    async with factory() as session:
        session.add_all([MetadataEntryORM(entity_id=entity_id, key=key, data={}) for _ in range(2)])
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
async def test_attach_replaces_the_entry_for_its_key(seeded) -> None:
    factory, entity_id, key = seeded
    for value in (1, 2):
        async with factory() as db:
            await metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={"v": value}), db=db)
    assert await _stored(factory, entity_id, key) == [{"v": 2}]


@pytest.mark.asyncio
async def test_attach_losing_a_race_for_its_key_answers_409(seeded, monkeypatch) -> None:
    factory, entity_id, key = seeded
    _commit_rival_entry_after_load(monkeypatch, metadata, factory, key)
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={}), db=db)
    assert exc.value.status_code == 409
    assert await _stored(factory, entity_id, key) == [{"rival": True}]


@pytest.mark.asyncio
async def test_artifact_upload_losing_a_race_for_its_key_answers_409(seeded, monkeypatch) -> None:
    factory, entity_id, key = seeded
    _commit_rival_entry_after_load(monkeypatch, artifacts, factory, key)
    upload = UploadFile(io.BytesIO(b"x"), filename="a1")
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await artifacts.upload_artifact(entity_id, key, "a1", file=upload, db=db)
    assert exc.value.status_code == 409
    assert await _stored(factory, entity_id, key) == [{"rival": True}]
