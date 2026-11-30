"""Every upload writes a file of its own: a record and its file always belong together, whatever runs alongside.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import asyncio
import io
import os
import time
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import artifacts, entities, helpers, metadata
from app.db.models import ArtifactORM, DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services.artifact_pruner import PRUNE_GRACE_SECONDS, prune_orphan_artifacts
from app.services.artifact_store import ArtifactStore, UnsafeArtifactPath
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the artifact file tests",
)


@pytest_asyncio.fixture
async def ctx(monkeypatch, tmp_path):
    """Session factory, store, an entity and a registered ``key``; removed afterwards."""
    store = ArtifactStore(tmp_path / "store")
    monkeypatch.setattr(helpers, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    # Pre-ping: a test ends a pooled connection from the server side.
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"), pool_pre_ping=True)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    entity_id, key = uuid4(), f"t-{uuid4().hex[:8]}"
    async with factory() as session:
        session.add_all([MetadataSchemaORM(key=key, schema={}), DataEntityORM(id=entity_id)])
        await session.commit()
    yield factory, store, entity_id, key
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id == entity_id))
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key == key))
        await session.commit()
    await engine.dispose()


async def _upload(factory, entity_id, key, artifact_id: str, content: bytes, db=None):
    upload = UploadFile(io.BytesIO(content), filename=f"{content[:16].decode()}.txt")
    if db is not None:
        return await artifacts.upload_artifact(entity_id, key, artifact_id, file=upload, access=ADMIN, db=db)
    async with factory() as db:
        return await artifacts.upload_artifact(entity_id, key, artifact_id, file=upload, access=ADMIN, db=db)


async def _attach(factory, entity_id, key, artifact_ids: list[str]):
    entry = MetadataEntry(key=key, data={}, artifacts=[{"id": a} for a in artifact_ids])
    async with factory() as db:
        return await metadata.attach_metadata(entity_id, entry, access=ADMIN, db=db)


async def _download(factory, entity_id, key, artifact_id: str) -> bytes | int:
    async with factory() as db:
        try:
            response = await artifacts.download_artifact(entity_id, key, artifact_id, access=ADMIN, db=db)
        except HTTPException as exc:
            return exc.status_code
    return b"".join([chunk async for chunk in response.body_iterator])


def _files(store: ArtifactStore, entity_id) -> list[Path]:
    """Every file below the entity's folder."""
    return sorted(p for p in (store.base_dir / str(entity_id)).rglob("*") if p.is_file())


async def _waits_for_a_lock(factory, pid: int) -> bool:
    waiting = text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' AND NOT granted")
    for _ in range(100):
        async with factory() as session:
            if await session.scalar(waiting, {"pid": pid}):
                return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_an_upload_whose_commit_fails_keeps_the_old_file_and_leaves_no_new_one(ctx, monkeypatch) -> None:
    factory, store, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    before = _files(store, entity_id)
    load = artifacts.require_entity

    async def load_then_lose_the_connection(db, entity_id):
        entity = await load(db, entity_id)
        pid = await db.scalar(select(func.pg_backend_pid()))
        async with factory() as admin:
            await admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        return entity

    monkeypatch.setattr(artifacts, "require_entity", load_then_lose_the_connection)
    with pytest.raises(Exception):
        await _upload(factory, entity_id, key, "a1", b"new")
    monkeypatch.setattr(artifacts, "require_entity", load)

    assert await _download(factory, entity_id, key, "a1") == b"old"
    assert _files(store, entity_id) == before


@pytest.mark.asyncio
async def test_an_upload_whose_commit_may_have_happened_keeps_its_new_file(ctx) -> None:
    # A connection lost during COMMIT leaves open whether it happened; deleting the file could strand the record.
    factory, store, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    async with factory() as db:
        commit = db.commit

        async def commit_then_lose_the_answer():
            await commit()
            raise ConnectionError("connection lost before the commit was confirmed")

        db.commit = commit_then_lose_the_answer
        with pytest.raises(ConnectionError):
            await _upload(factory, entity_id, key, "a1", b"new", db=db)

    assert await _download(factory, entity_id, key, "a1") == b"new"


@pytest.mark.asyncio
async def test_a_download_started_before_a_re_upload_returns_exactly_the_old_bytes(ctx) -> None:
    factory, _, entity_id, key = ctx
    old, new = b"o" * 100_000, b"n" * 10
    await _upload(factory, entity_id, key, "a1", old)
    async with factory() as db:
        before = await artifacts.download_artifact(entity_id, key, "a1", access=ADMIN, db=db)
        await _upload(factory, entity_id, key, "a1", new)
        assert b"".join([chunk async for chunk in before.body_iterator]) == old
    assert await _download(factory, entity_id, key, "a1") == new


@pytest.mark.asyncio
async def test_a_download_that_read_the_record_before_a_re_upload_returns_the_new_bytes(ctx, monkeypatch) -> None:
    # The re-upload commits and deletes the file the download's record names before the download opens it.
    factory, _, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    load = artifacts.require_entity

    async def load_then_re_upload(db, entity_id):
        entity = await load(db, entity_id)
        monkeypatch.setattr(artifacts, "require_entity", load)
        await _upload(factory, entity_id, key, "a1", b"new")
        return entity

    monkeypatch.setattr(artifacts, "require_entity", load_then_re_upload)
    assert await _download(factory, entity_id, key, "a1") == b"new"


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["upload", "replace"])
async def test_a_replace_keeping_an_artifact_and_its_re_upload_leave_a_record_and_its_file(
    ctx, monkeypatch, first: str
) -> None:
    factory, store, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    module = artifacts if first == "upload" else metadata
    load, loaded, go_on = module.require_entity, asyncio.Event(), asyncio.Event()

    async def load_and_wait(db, entity_id):
        entity = await load(db, entity_id)
        loaded.set()
        await go_on.wait()
        return entity

    monkeypatch.setattr(module, "require_entity", load_and_wait)
    writes = {
        "upload": lambda: _upload(factory, entity_id, key, "a1", b"new"),
        "replace": lambda: _attach(factory, entity_id, key, ["a1"]),
    }
    first_write = asyncio.create_task(writes.pop(first)())
    await loaded.wait()
    [second] = writes.values()
    second_write = asyncio.create_task(second())
    # The second writer waits for the entity's lock; were there none, it would finish meanwhile.
    await asyncio.wait([second_write], timeout=1)
    go_on.set()
    await asyncio.gather(first_write, second_write)

    assert await _download(factory, entity_id, key, "a1") == b"new"
    assert len(_files(store, entity_id)) == 1


@pytest.mark.asyncio
async def test_an_upload_right_after_a_replace_dropped_its_artifact_keeps_its_file(ctx, monkeypatch) -> None:
    # The replace deletes the files it dropped after its commit; the upload may have written meanwhile.
    factory, _, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    commit = metadata.commit_metadata_write

    async def commit_then_upload(db, entity_id, key):
        updated = await commit(db, entity_id, key)
        await _upload(factory, entity_id, key, "a1", b"new")
        return updated

    monkeypatch.setattr(metadata, "commit_metadata_write", commit_then_upload)
    await _attach(factory, entity_id, key, [])
    assert await _download(factory, entity_id, key, "a1") == b"new"


@pytest.mark.asyncio
async def test_an_upload_right_after_its_key_was_deleted_keeps_its_file(ctx, monkeypatch) -> None:
    factory, _, entity_id, key = ctx
    await _upload(factory, entity_id, key, "a1", b"old")
    commit = metadata.commit_and_return_entity

    async def commit_then_upload(db, entity_id):
        updated = await commit(db, entity_id)
        await _upload(factory, entity_id, key, "a2", b"new")
        return updated

    monkeypatch.setattr(metadata, "commit_and_return_entity", commit_then_upload)
    async with factory() as db:
        await metadata.delete_metadata_entry(entity_id, key, access=ADMIN, db=db)
    assert await _download(factory, entity_id, key, "a2") == b"new"


@pytest.mark.asyncio
async def test_listing_an_artifact_never_uploaded_does_not_adopt_a_file_named_after_it(ctx) -> None:
    factory, store, entity_id, key = ctx
    store.save(str(entity_id), key, "a9", io.BytesIO(b"left over"))
    await _attach(factory, entity_id, key, ["a9"])
    assert await _download(factory, entity_id, key, "a9") == 404


async def _seed_uploaded_before_stored_names(factory, store, entity_id, key, artifact_ids: list[str]) -> None:
    """Records and files as the service wrote them before stored names: each file named after its artifact."""
    async with factory() as session:
        entry = MetadataEntryORM(
            entity_id=entity_id, key=key, data={}, artifacts=[ArtifactORM(artifact_id=a) for a in artifact_ids]
        )
        session.add(entry)
        await session.commit()
    for artifact_id in artifact_ids:
        if not (store.base_dir / str(entity_id) / key / artifact_id.replace("/", "_")).exists():
            store.save(str(entity_id), key, artifact_id, io.BytesIO(artifact_id.encode()))


@pytest.mark.asyncio
async def test_files_uploaded_before_stored_names_are_served_kept_replaced_and_deleted(ctx) -> None:
    factory, store, entity_id, key = ctx
    await _seed_uploaded_before_stored_names(factory, store, entity_id, key, ["kept", "dropped", "re-uploaded"])
    folder = store.base_dir / str(entity_id) / key
    assert await _download(factory, entity_id, key, "kept") == b"kept"

    await _attach(factory, entity_id, key, ["kept", "re-uploaded"])
    assert sorted(p.name for p in folder.iterdir()) == ["kept", "re-uploaded"]
    await _upload(factory, entity_id, key, "re-uploaded", b"new")
    assert "re-uploaded" not in [p.name for p in folder.iterdir()]
    assert len(_files(store, entity_id)) == 2
    assert [await _download(factory, entity_id, key, a) for a in ("kept", "re-uploaded")] == [b"kept", b"new"]

    async with factory() as db:
        await metadata.delete_metadata_entry(entity_id, key, access=ADMIN, db=db)
    assert not (store.base_dir / str(entity_id)).exists()


@pytest.mark.asyncio
async def test_an_entity_delete_deletes_the_files_of_both_kinds_of_record(ctx) -> None:
    factory, store, entity_id, key = ctx
    await _seed_uploaded_before_stored_names(factory, store, entity_id, key, ["before"])
    await _upload(factory, entity_id, key, "after", b"after")
    assert len(_files(store, entity_id)) == 2
    async with factory() as db:
        await entities.delete_entity(entity_id, access=ADMIN, db=db)
    assert not (store.base_dir / str(entity_id)).exists()


@pytest.mark.asyncio
async def test_prune_keeps_the_files_records_point_at_by_either_name(ctx) -> None:
    factory, store, entity_id, key = ctx
    await _seed_uploaded_before_stored_names(factory, store, entity_id, key, ["before"])
    await _upload(factory, entity_id, key, "after", b"after")
    referenced = _files(store, entity_id)
    store.save(str(entity_id), key, "orphan-before", io.BytesIO(b"x"))
    store.save(str(entity_id), key, uuid4().hex, io.BytesIO(b"x"))
    then = time.time() - PRUNE_GRACE_SECONDS - 60
    for path in _files(store, entity_id):
        os.utime(path, (then, then))
    async with factory() as db:
        stats = await prune_orphan_artifacts(db, store)
    assert _files(store, entity_id) == referenced
    assert stats.deleted_files == 2
    assert [await _download(factory, entity_id, key, a) for a in ("before", "after")] == [b"before", b"after"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_name", ["../../outside", "..", "a/b", "before", "A" * 32], ids=str)
async def test_a_stored_name_the_service_cannot_have_generated_is_refused(ctx, stored_name: str) -> None:
    # Someone edited the record; the name must not be followed, not even to a file of the same key.
    factory, store, entity_id, key = ctx
    await _seed_uploaded_before_stored_names(factory, store, entity_id, key, ["before"])
    await _upload(factory, entity_id, key, "a1", b"a1")
    files = _files(store, entity_id)
    async with factory() as session:
        await session.execute(
            update(ArtifactORM).where(ArtifactORM.artifact_id == "a1").values(stored_name=stored_name)
        )
        await session.commit()

    async with factory() as db:
        with pytest.raises(UnsafeArtifactPath) as exc:
            await artifacts.download_artifact(entity_id, key, "a1", access=ADMIN, db=db)
    assert stored_name not in str(exc.value)
    await _attach(factory, entity_id, key, ["before"])
    assert _files(store, entity_id) == files


@pytest.mark.asyncio
async def test_dropping_one_of_two_ids_that_share_a_file_from_before_stored_names_keeps_it(ctx) -> None:
    # The store maps "/" to "_": before stored names, "a/b" and "a_b" named one file.
    factory, store, entity_id, key = ctx
    await _seed_uploaded_before_stored_names(factory, store, entity_id, key, ["a_b", "a/b"])
    await _attach(factory, entity_id, key, ["a_b"])
    assert await _download(factory, entity_id, key, "a_b") == b"a_b"


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_id", ["..", ".", "é" * 128], ids=["dotdot", "dot", "256-bytes"])
async def test_an_upload_refuses_an_artifact_id_that_names_no_file_and_writes_nothing(ctx, artifact_id: str) -> None:
    factory, store, entity_id, key = ctx
    with pytest.raises(UnsafeArtifactPath):
        await _upload(factory, entity_id, key, artifact_id, b"x")
    assert _files(store, entity_id) == []


@pytest.mark.asyncio
async def test_a_request_can_neither_set_nor_read_a_stored_name(ctx) -> None:
    factory, _, entity_id, key = ctx
    uploaded = await _upload(factory, entity_id, key, "a1", b"a1")
    async with factory() as session:
        name = await session.scalar(select(ArtifactORM.stored_name).where(ArtifactORM.artifact_id == "a1"))
    # Another artifact's stored name, sent along by a client that learned it somehow.
    sent = {"key": key, "data": {}, "artifacts": [{"id": "a1"}, {"id": "a2", "stored_name": name}]}
    async with factory() as db:
        replaced = await metadata.attach_metadata(entity_id, MetadataEntry.model_validate(sent), access=ADMIN, db=db)
    async with factory() as db:
        read = await entities.get_entity(entity_id, access=ADMIN, db=db)

    assert [name in answer.model_dump_json() for answer in (uploaded, replaced, read)] == [False] * 3
    assert [await _download(factory, entity_id, key, a) for a in ("a1", "a2")] == [b"a1", 404]
