"""Metadata writes that race a delete: 404 once the entity is gone, 409 when a retry can succeed.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import io
import os
from uuid import uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import artifacts, helpers, metadata
from app.db.models import DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services.artifact_store import ArtifactStore
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the metadata write race tests",
)


@pytest_asyncio.fixture
async def seed(monkeypatch, tmp_path):
    """Returns ``seed(with_entry) -> (factory, entity_id, key)``; everything is removed afterwards."""
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(helpers, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    key, entity_ids = f"t-{uuid4().hex[:8]}", []
    async with factory() as session:
        session.add(MetadataSchemaORM(key=key, schema={}))
        await session.commit()

    async def _seed(with_entry: bool):
        entity = DataEntityORM(id=uuid4())
        if with_entry:
            entity.metadata_entries.append(MetadataEntryORM(key=key, data={}))
        async with factory() as session:
            session.add(entity)
            await session.commit()
        entity_ids.append(entity.id)
        return factory, entity.id, key

    yield _seed
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id.in_(entity_ids)))
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key == key))
        await session.commit()
    await engine.dispose()


def _rival_after_load(monkeypatch, module, factory, statement) -> None:
    """A concurrent request commits ``statement`` between the endpoint's load and its commit."""
    load = module.require_entity

    async def load_then_rival(db, entity_id):
        entity = await load(db, entity_id)
        async with factory() as rival:
            await rival.execute(statement)
            await rival.commit()
        return entity

    monkeypatch.setattr(module, "require_entity", load_then_rival)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacing", [False, True])
async def test_attach_while_the_entity_is_deleted_is_404(seed, monkeypatch, replacing: bool) -> None:
    factory, entity_id, key = await seed(with_entry=replacing)
    _rival_after_load(monkeypatch, metadata, factory, delete(DataEntityORM).where(DataEntityORM.id == entity_id))
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={}), access=ADMIN, db=db)
    assert (exc.value.status_code, exc.value.detail) == (404, "Entity not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("key_exists", [False, True])
async def test_upload_while_the_entity_is_deleted_is_404(seed, monkeypatch, key_exists: bool) -> None:
    factory, entity_id, key = await seed(with_entry=key_exists)
    _rival_after_load(monkeypatch, artifacts, factory, delete(DataEntityORM).where(DataEntityORM.id == entity_id))
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await artifacts.upload_artifact(
                entity_id, key, "a1", file=UploadFile(io.BytesIO(b"x")), access=ADMIN, db=db
            )
    assert (exc.value.status_code, exc.value.detail) == (404, "Entity not found")


@pytest.mark.asyncio
async def test_upload_while_its_entry_is_deleted_is_409(seed, monkeypatch) -> None:
    factory, entity_id, key = await seed(with_entry=True)
    entry = delete(MetadataEntryORM).where(MetadataEntryORM.entity_id == entity_id, MetadataEntryORM.key == key)
    _rival_after_load(monkeypatch, artifacts, factory, entry)
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await artifacts.upload_artifact(
                entity_id, key, "a1", file=UploadFile(io.BytesIO(b"x")), access=ADMIN, db=db
            )
    assert (exc.value.status_code, exc.value.detail) == (
        409,
        f"Metadata key '{key}' was deleted or replaced concurrently; retry",
    )


@pytest.mark.asyncio
async def test_other_integrity_errors_are_not_answered(seed) -> None:
    factory, entity_id, key = await seed(with_entry=False)
    async with factory() as db:
        db.add(MetadataEntryORM(entity_id=entity_id, key=None, data={}))
        with pytest.raises(IntegrityError):
            await helpers.commit_metadata_write(db, entity_id, key)
