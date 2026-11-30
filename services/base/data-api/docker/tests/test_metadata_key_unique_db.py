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
import tokens
from app.api.v1.endpoints import artifacts, helpers, metadata
from app.db.models import DataEntityORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import MetadataEntry
from app.services.artifact_store import ArtifactStore
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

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
            await metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={"v": value}), access=ADMIN, db=db)
    assert await _stored(factory, entity_id, key) == [{"v": 2}]


@pytest.mark.asyncio
async def test_attach_losing_a_race_for_its_key_answers_409(seeded, monkeypatch) -> None:
    factory, entity_id, key = seeded
    _commit_rival_entry_after_load(monkeypatch, metadata, factory, key)
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await metadata.attach_metadata(entity_id, MetadataEntry(key=key, data={}), access=ADMIN, db=db)
    assert exc.value.status_code == 409
    assert await _stored(factory, entity_id, key) == [{"rival": True}]


@pytest.mark.asyncio
async def test_artifact_upload_losing_a_race_for_its_key_answers_409(seeded, monkeypatch) -> None:
    factory, entity_id, key = seeded
    _commit_rival_entry_after_load(monkeypatch, artifacts, factory, key)
    upload = UploadFile(io.BytesIO(b"x"), filename="a1")
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await artifacts.upload_artifact(entity_id, key, "a1", file=upload, access=ADMIN, db=db)
    assert exc.value.status_code == 409
    assert await _stored(factory, entity_id, key) == [{"rival": True}]


async def _upload(factory, entity_id, key, artifact_id: str) -> dict:
    """Uploads ``<artifact_id> bytes``; returns the entry as an answer lists it."""
    upload = UploadFile(io.BytesIO(f"{artifact_id} bytes".encode()), filename=f"{artifact_id}.html")
    async with factory() as db:
        entity = await artifacts.upload_artifact(entity_id, key, artifact_id, file=upload, access=ADMIN, db=db)
    return next(entry for entry in entity.model_dump(mode="json")["metadata"] if entry["key"] == key)


async def _downloads(factory, entity_id, key, artifact_ids) -> dict[str, bytes | int]:
    answers = {}
    for artifact_id in artifact_ids:
        async with factory() as db:
            try:
                response = await artifacts.download_artifact(entity_id, key, artifact_id, access=ADMIN, db=db)
            except HTTPException as exc:
                answers[artifact_id] = exc.status_code
                continue
        answers[artifact_id] = b"".join([chunk async for chunk in response.body_iterator])
    return answers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kept, downloads",
    [
        (["a1", "a2"], {"a1": b"a1 bytes", "a2": b"a2 bytes"}),
        (["a2"], {"a1": 404, "a2": b"a2 bytes"}),
        ([], {"a1": 404, "a2": 404}),
    ],
    ids=["same-list", "shorter-list", "empty-list"],
)
async def test_replacing_an_entry_deletes_only_the_files_it_no_longer_lists(seeded, kept, downloads) -> None:
    factory, entity_id, key = seeded
    await _upload(factory, entity_id, key, "a1")
    listed = (await _upload(factory, entity_id, key, "a2"))["artifacts"]
    # A dropped artifact is no longer listed, so its download is 404 whether or not a file is left.
    entry = MetadataEntry(key=key, data={"edited": True}, artifacts=[a for a in listed if a["id"] in kept])
    async with factory() as db:
        await metadata.attach_metadata(entity_id, entry, access=ADMIN, db=db)

    assert await _downloads(factory, entity_id, key, ["a1", "a2"]) == downloads
    on_disk = list((helpers.get_artifact_store().base_dir / str(entity_id) / key).glob("*"))
    assert len(on_disk) == len(kept)


@pytest.mark.asyncio
async def test_a_data_ui_edit_keeps_the_entry_files(seeded) -> None:
    factory, entity_id, key = seeded
    await _upload(factory, entity_id, key, "thumbnail")
    original = await _upload(factory, entity_id, key, "report-validation")
    # data-ui (MetadataEntriesAccordion.vue) re-sends the stored artifacts with edited data.
    edit = {"key": key, "data": {**original["data"], "note": "edited"}, "artifacts": original["artifacts"]}
    async with factory() as db:
        await metadata.attach_metadata(entity_id, MetadataEntry.model_validate(edit), access=ADMIN, db=db)

    answers = await _downloads(factory, entity_id, key, ["thumbnail", "report-validation"])
    assert answers == {"thumbnail": b"thumbnail bytes", "report-validation": b"report-validation bytes"}


@pytest.mark.asyncio
async def test_dropping_an_id_that_shares_a_kept_id_s_file_keeps_the_file(seeded) -> None:
    # The store maps "/" to "_", so "a/b" (listable through attach) and "a_b" name one file.
    factory, entity_id, key = seeded
    uploaded = (await _upload(factory, entity_id, key, "a_b"))["artifacts"]
    for listed in ([{"id": "a/b"}, *uploaded], uploaded):
        async with factory() as db:
            await metadata.attach_metadata(
                entity_id, MetadataEntry(key=key, data={}, artifacts=listed), access=ADMIN, db=db
            )

    assert await _downloads(factory, entity_id, key, ["a_b"]) == {"a_b": b"a_b bytes"}
