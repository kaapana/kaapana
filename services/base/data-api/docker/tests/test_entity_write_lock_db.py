"""Writes of one entity's metadata entries and artifacts run one after another and read what the one before committed.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import asyncio
import io
import os
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import artifacts, entities, helpers, metadata
from app.auth import Access
from app.db.models import DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services.artifact_store import ArtifactStore
from data_api_auth import Caller, Right
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the entity write lock tests",
)


@pytest_asyncio.fixture
async def ctx(monkeypatch, tmp_path):
    """Session factory, two entities whose ``key`` entry holds ``{"old": True}``, and ``key``; removed afterwards.

    The two ids share their first 64 bits.
    """
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(helpers, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    first = uuid4()
    key, ids = f"t-{uuid4().hex[:8]}", [first, UUID(bytes=first.bytes[:8] + uuid4().bytes[8:])]
    async with factory() as session:
        session.add(MetadataSchemaORM(key=key, schema={}))
        for entity_id in ids:
            session.add(DataEntityORM(id=entity_id, metadata_entries=[MetadataEntryORM(key=key, data={"old": True})]))
        await session.commit()
    yield factory, ids, key
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id.in_(ids)))
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key == key))
        await session.commit()
    await engine.dispose()


async def _waits_for_a_lock(factory, pid: int) -> bool:
    waiting = text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' AND NOT granted")
    for _ in range(100):
        async with factory() as session:
            if await session.scalar(waiting, {"pid": pid}):
                return True
        await asyncio.sleep(0.05)
    return False


async def _behind_a_writer(factory, entity_id, changes, endpoint):
    """Runs ``endpoint(db)`` while another transaction holds the entity's lock; that one commits ``changes`` as
    soon as the endpoint waits for the lock. Returns what the endpoint returned or raised."""
    async with factory() as holder, factory() as db:
        await helpers.lock_entity(holder, entity_id)
        pid = await db.scalar(select(func.pg_backend_pid()))
        call = asyncio.create_task(endpoint(db))
        waited = await _waits_for_a_lock(factory, pid)
        for change in changes:
            await holder.execute(change)
        await holder.commit()
        [outcome] = await asyncio.gather(call, return_exceptions=True)
    assert waited, "the endpoint did not wait for the entity's lock"
    return outcome


def _entry_replace(entity_id, key):
    """What a replace by the writer before commits: the key's entry is a new row."""
    gone = delete(MetadataEntryORM).where(MetadataEntryORM.entity_id == entity_id, MetadataEntryORM.key == key)
    return [gone, insert(MetadataEntryORM).values(entity_id=entity_id, key=key, data={"before": True})]


async def _entries(factory, entity_id) -> dict[str, dict]:
    async with factory() as session:
        rows = await session.execute(
            select(MetadataEntryORM.key, MetadataEntryORM.data).where(MetadataEntryORM.entity_id == entity_id)
        )
        return dict(rows.all())


@pytest.mark.asyncio
async def test_an_upload_waits_and_then_writes_into_the_entry_the_writer_before_left(ctx) -> None:
    factory, (entity_id, _), key = ctx
    upload = UploadFile(io.BytesIO(b"new"), filename="a1")
    outcome = await _behind_a_writer(
        factory,
        entity_id,
        _entry_replace(entity_id, key),
        lambda db: artifacts.upload_artifact(entity_id, key, "a1", file=upload, access=ADMIN, db=db),
    )
    assert not isinstance(outcome, BaseException), outcome
    [entry] = [m for m in outcome.metadata if m.key == key]
    assert (entry.data, [a.id for a in entry.artifacts]) == ({"before": True}, ["a1"])


@pytest.mark.asyncio
async def test_a_replace_waits_and_then_replaces_the_entry_the_writer_before_left(ctx) -> None:
    factory, (entity_id, _), key = ctx
    outcome = await _behind_a_writer(
        factory,
        entity_id,
        _entry_replace(entity_id, key),
        lambda db: metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={"new": True}), access=ADMIN, db=db),
    )
    assert not isinstance(outcome, BaseException), outcome
    assert await _entries(factory, entity_id) == {key: {"new": True}}


@pytest.mark.asyncio
async def test_an_entry_delete_waits_and_then_deletes_the_entry_the_writer_before_left(ctx) -> None:
    factory, (entity_id, _), key = ctx
    outcome = await _behind_a_writer(
        factory,
        entity_id,
        _entry_replace(entity_id, key),
        lambda db: metadata.delete_metadata_entry(entity_id, key, access=ADMIN, db=db),
    )
    assert not isinstance(outcome, BaseException), outcome
    assert await _entries(factory, entity_id) == {}


@pytest.mark.asyncio
async def test_an_entity_delete_waits_and_then_finds_the_entity_gone(ctx) -> None:
    factory, (entity_id, _), _ = ctx
    outcome = await _behind_a_writer(
        factory,
        entity_id,
        [delete(DataEntityORM).where(DataEntityORM.id == entity_id)],
        lambda db: entities.delete_entity(entity_id, access=ADMIN, db=db),
    )
    assert isinstance(outcome, HTTPException), outcome
    assert (outcome.status_code, outcome.detail) == (404, "Entity not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["attach", "upload"])
async def test_a_metadata_write_waits_and_then_finds_the_entity_gone(ctx, change: str) -> None:
    factory, (entity_id, _), key = ctx
    write = {
        "attach": lambda db: metadata.attach_metadata(
            entity_id, MetadataEntry(key=key, data={"new": True}), access=ADMIN, db=db
        ),
        "upload": lambda db: artifacts.upload_artifact(
            entity_id, key, "a1", file=UploadFile(io.BytesIO(b"x"), filename="a1"), access=ADMIN, db=db
        ),
    }[change]
    outcome = await _behind_a_writer(
        factory, entity_id, [delete(DataEntityORM).where(DataEntityORM.id == entity_id)], write
    )
    assert isinstance(outcome, HTTPException), outcome
    assert (outcome.status_code, outcome.detail) == (404, "Entity not found")


@pytest.mark.asyncio
async def test_writers_of_another_entity_do_not_wait(ctx) -> None:
    factory, (locked, other), key = ctx
    async with factory() as holder:
        await helpers.lock_entity(holder, locked)
        async with factory() as db:
            upload = UploadFile(io.BytesIO(b"x"), filename="a1")
            await asyncio.wait_for(
                artifacts.upload_artifact(other, key, "a1", file=upload, access=ADMIN, db=db), timeout=10
            )
        async with factory() as db:
            entry = MetadataEntry(key=key, data={"new": True})
            await asyncio.wait_for(metadata.attach_metadata(other, entry, access=ADMIN, db=db), timeout=10)
        async with factory() as db:
            await asyncio.wait_for(metadata.delete_metadata_entry(other, key, access=ADMIN, db=db), timeout=10)
        async with factory() as db:
            await asyncio.wait_for(entities.delete_entity(other, access=ADMIN, db=db), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["attach", "upload", "delete-entity"])
async def test_a_write_waits_and_then_finds_the_entity_moved_out_of_reach(ctx, write: str) -> None:
    # The access check reads the project after the lock: before it, the move below would go unseen.
    factory, (entity_id, _), key = ctx
    home, elsewhere = uuid4(), uuid4()
    async with factory() as session:
        session.add(MetadataEntryORM(entity_id=entity_id, key="permissions", data={"project": str(home)}))
        await session.commit()
    rights = {Right.METADATA_READ: frozenset({home}), Right.METADATA_WRITE: frozenset({home})}
    member = Access(Caller(sub="member", is_admin=False, projects=rights), None)
    endpoint = {
        "attach": lambda db: metadata.attach_metadata(
            entity_id, MetadataEntry(key=key, data={"new": True}), access=member, db=db
        ),
        "upload": lambda db: artifacts.upload_artifact(
            entity_id, key, "a1", file=UploadFile(io.BytesIO(b"x"), filename="a1"), access=member, db=db
        ),
        "delete-entity": lambda db: entities.delete_entity(entity_id, access=member, db=db),
    }[write]
    move = (
        update(MetadataEntryORM)
        .where(MetadataEntryORM.entity_id == entity_id, MetadataEntryORM.key == "permissions")
        .values(data={"project": str(elsewhere)})
    )
    outcome = await _behind_a_writer(factory, entity_id, [move], endpoint)
    assert isinstance(outcome, HTTPException), outcome
    assert (outcome.status_code, outcome.detail) == (404, "Entity not found")
    assert await _entries(factory, entity_id) == {key: {"old": True}, "permissions": {"project": str(elsewhere)}}
