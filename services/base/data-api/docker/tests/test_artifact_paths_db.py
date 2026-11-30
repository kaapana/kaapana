"""Endpoints that reach the artifact store stay inside the entity's own folders, also for data stored before.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import io
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import artifacts, helpers, metadata
from app.db.models import ArtifactORM, DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services import artifact_pruner
from app.services.artifact_pruner import PRUNE_GRACE_SECONDS, prune_orphan_artifacts
from app.services.artifact_store import ArtifactStore, UnsafeArtifactPath
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the artifact path tests",
)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


async def _araised(call) -> type[BaseException] | None:
    try:
        await call()
    except Exception as exc:
        return type(exc)
    return None


@pytest_asyncio.fixture
async def ctx(monkeypatch, tmp_path):
    """Session factory, store, an entity with an artifact under ``key`` and a stored ``..`` entry, ``key``, root.

    The store also holds an artifact of another entity. The ``..`` entry and its schema stand for
    data written before such keys were refused.
    """
    store = ArtifactStore(tmp_path / "store")
    monkeypatch.setattr(helpers, "get_artifact_store", lambda: store)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    entity_id, key = uuid4(), f"t-{uuid4().hex[:8]}"
    store.save(str(uuid4()), "k", "theirs", io.BytesIO(b"theirs"))
    store.save(str(entity_id), key, "mine", io.BytesIO(b"mine"))
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        had_dotdot = await session.scalar(select(MetadataSchemaORM.id).where(MetadataSchemaORM.key == ".."))
        if had_dotdot is None:
            session.add(MetadataSchemaORM(key="..", schema={}))
        entries = [
            MetadataEntryORM(key="..", data={}, artifacts=[ArtifactORM(artifact_id="x")]),
            MetadataEntryORM(key=key, data={}, artifacts=[ArtifactORM(artifact_id="mine")]),
        ]
        session.add_all([MetadataSchemaORM(key=key, schema={}), DataEntityORM(id=entity_id, metadata_entries=entries)])
        await session.commit()
    yield factory, store, entity_id, key, tmp_path
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id == entity_id))
        doomed = [key] if had_dotdot is not None else [key, ".."]
        await session.execute(delete(MetadataSchemaORM).where(MetadataSchemaORM.key.in_(doomed)))
        await session.commit()
    await engine.dispose()


async def _keys(factory, entity_id) -> list[str]:
    async with factory() as session:
        stmt = (
            select(MetadataEntryORM.key).where(MetadataEntryORM.entity_id == entity_id).order_by(MetadataEntryORM.key)
        )
        return list((await session.scalars(stmt)).all())


@pytest.mark.asyncio
async def test_a_stored_dotdot_entry_is_deleted_without_touching_other_folders(ctx) -> None:
    factory, _, entity_id, key, root = ctx
    before = _tree(root)
    async with factory() as db:
        await metadata.delete_metadata_entry(entity_id, "..", access=ADMIN, db=db)
    assert _tree(root) == before
    assert await _keys(factory, entity_id) == [key]


@pytest.mark.asyncio
async def test_replacing_a_stored_dotdot_entry_touches_no_other_folder(ctx) -> None:
    factory, _, entity_id, key, root = ctx
    before = _tree(root)
    async with factory() as db:
        await metadata.attach_metadata(entity_id, MetadataEntry(key="..", data={"new": True}), access=ADMIN, db=db)
    assert _tree(root) == before
    assert await _keys(factory, entity_id) == ["..", key]


@pytest.mark.asyncio
async def test_a_stored_dotdot_artifact_is_not_served_from_outside_its_folder(ctx) -> None:
    factory, store, entity_id, _, root = ctx
    # Where an upload under '..' used to write it: beside the entity folders.
    (root / "store" / "x").write_bytes(b"outside the entity")
    async with factory() as db:
        raised = await _araised(lambda: artifacts.download_artifact(entity_id, "..", "x", access=ADMIN, db=db))
    assert raised is UnsafeArtifactPath


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_id", ["..", ".", "", "é" * 128])
async def test_attach_refuses_an_artifact_id_that_names_no_file(ctx, artifact_id: str) -> None:
    factory, _, entity_id, key, _ = ctx
    entry = MetadataEntry(key=key, data={}, artifacts=[{"id": artifact_id}])
    async with factory() as db:
        raised = await _araised(lambda: metadata.attach_metadata(entity_id, entry, access=ADMIN, db=db))
    assert raised is UnsafeArtifactPath
    assert await _keys(factory, entity_id) == ["..", key]


def _age(root: Path, seconds: float = PRUNE_GRACE_SECONDS + 60) -> None:
    """Backdates every file below ``root`` (links untouched) past the prune grace."""
    then = time.time() - seconds
    for folder, _, files in os.walk(os.fsencode(root)):
        for name in files:
            path = os.path.join(folder, name)
            if not os.path.islink(path):
                os.utime(path, (then, then))


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [0, PRUNE_GRACE_SECONDS - 60, PRUNE_GRACE_SECONDS + 60], ids=["fresh", "recent", "old"])
async def test_prune_skips_an_orphan_written_within_the_grace(ctx, age: float) -> None:
    # An upload writes its file before it commits; a prune between the two must not take the file.
    factory, store, _, _, root = ctx
    _age(root, age)
    async with factory() as db:
        stats = await prune_orphan_artifacts(db, store)
    orphans_left = [p.name for p in (root / "store").rglob("theirs")]
    old = age > PRUNE_GRACE_SECONDS
    assert orphans_left == ([] if old else ["theirs"])
    assert (stats.scanned_files, stats.deleted_files, stats.skipped_files) == ((2, 1, 1) if old else (2, 0, 2))


@pytest.mark.asyncio
async def test_prune_deletes_an_orphan_exactly_as_old_as_the_grace(ctx, monkeypatch) -> None:
    factory, store, _, _, root = ctx
    now = 1_800_000_000
    monkeypatch.setattr(artifact_pruner, "time", SimpleNamespace(time=lambda: float(now)))
    edge = (now - PRUNE_GRACE_SECONDS) * 10**9
    for path in (root / "store").rglob("*"):
        if path.is_file():
            os.utime(path, ns=(edge, edge))
    async with factory() as db:
        stats = await prune_orphan_artifacts(db, store)
    assert [p.name for p in (root / "store").rglob("theirs")] == []
    assert (stats.scanned_files, stats.deleted_files) == (2, 1)


@pytest.mark.asyncio
async def test_prune_deletes_orphans_but_nothing_reached_through_a_link(ctx) -> None:
    factory, store, entity_id, key, root = ctx
    elsewhere = root / "elsewhere"
    (elsewhere / "k").mkdir(parents=True)
    (elsewhere / "k" / "f").write_bytes(b"elsewhere")
    (root / "store" / str(uuid4())).symlink_to(elsewhere)
    _age(root)
    async with factory() as db:
        stats = await prune_orphan_artifacts(db, store)
    assert (elsewhere / "k" / "f").read_bytes() == b"elsewhere"
    kept = [p for p in (root / "store").iterdir() if not p.is_symlink()]
    assert kept == [root / "store" / str(entity_id)]
    assert (root / "store" / str(entity_id) / key / "mine").read_bytes() == b"mine"
    # The linked folder is not even listed.
    assert (stats.scanned_files, stats.deleted_files) == (2, 1)


@pytest.mark.asyncio
async def test_deleting_an_entry_whose_key_names_no_folder_is_routine(ctx, caplog) -> None:
    # A valid key (255 characters at most) of more than 255 bytes cannot name a folder, so it has none.
    factory, _, entity_id, _, _ = ctx
    long_key = "é" * 128
    async with factory() as session:
        session.add(
            MetadataEntryORM(entity_id=entity_id, key=long_key, data={}, artifacts=[ArtifactORM(artifact_id="x")])
        )
        await session.commit()
    with caplog.at_level(logging.INFO, logger=helpers.logger.name):
        async with factory() as db:
            await metadata.delete_metadata_entry(entity_id, long_key, access=ADMIN, db=db)
    assert [record.levelname for record in caplog.records if record.name == helpers.logger.name] == []
    assert long_key not in await _keys(factory, entity_id)


@pytest.mark.asyncio
async def test_prune_deletes_an_orphan_whose_name_is_not_utf8_and_goes_on(ctx) -> None:
    factory, store, entity_id, key, root = ctx
    key_dir = os.fsencode(root / "store" / str(entity_id) / key)
    for name in (b"\xff\xfe-orphan", b"zz-orphan"):
        with open(os.path.join(key_dir, name), "wb") as f:
            f.write(b"orphan")
    _age(root)
    async with factory() as db:
        stats = await prune_orphan_artifacts(db, store)
    assert sorted(os.listdir(key_dir)) == [b"mine"]
    assert (stats.scanned_files, stats.deleted_files) == (4, 3)
