"""Downloads answer for a missing file and for any filename, never with a 500 or a malformed header, and an
uploaded page never runs scripts on the platform origin.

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
from app.api.v1.endpoints import artifacts
from app.db.models import ArtifactORM, DataEntityORM, MetadataEntryORM
from app.services.artifact_store import ArtifactStore
from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
ADMIN = tokens.admin_access()

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the artifact download tests",
)

FILENAMES = {
    "plain": ("report.html", 'attachment; filename="report.html"'),
    "non-latin-1": ("漢字😀.txt", "attachment; filename*=utf-8''%E6%BC%A2%E5%AD%97%F0%9F%98%80.txt"),
    "quote": ('a"b.txt', "attachment; filename*=utf-8''a%22b.txt"),
    "semicolon": ("a;b.txt", "attachment; filename*=utf-8''a%3Bb.txt"),
    "cr-lf": ("a\r\nX-Injected: 1", "attachment; filename*=utf-8''a%0D%0AX-Injected%3A%201"),
    "space": ("with space.txt", "attachment; filename*=utf-8''with%20space.txt"),
    "slash": ("a/b.txt", "attachment; filename*=utf-8''a%2Fb.txt"),
}


@pytest_asyncio.fixture
async def ctx(monkeypatch, tmp_path):
    """Session factory and an entity whose key ``k`` lists one artifact per filename and an HTML ``page`` (with their
    files) and ``missing``."""
    store = ArtifactStore(tmp_path)
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    entity_id = uuid4()
    listed = [ArtifactORM(artifact_id=case, filename=name) for case, (name, _) in FILENAMES.items()]
    page = ArtifactORM(artifact_id="page", filename="page.html", content_type="text/html")
    entry = MetadataEntryORM(key="k", data={}, artifacts=[*listed, page, ArtifactORM(artifact_id="missing")])
    async with factory() as session:
        session.add(DataEntityORM(id=entity_id, metadata_entries=[entry]))
        await session.commit()
    for case in FILENAMES:
        store.save(str(entity_id), "k", case, io.BytesIO(case.encode()))
    store.save(str(entity_id), "k", "page", io.BytesIO(b"<script>alert(document.cookie)</script>"))
    yield factory, entity_id
    async with factory() as session:
        await session.execute(delete(DataEntityORM).where(DataEntityORM.id == entity_id))
        await session.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_listed_artifact_without_its_file_is_404(ctx) -> None:
    factory, entity_id = ctx
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await artifacts.download_artifact(entity_id, "k", "missing", access=ADMIN, db=db)
    assert (exc.value.status_code, exc.value.detail) == (404, "Artifact file is missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(FILENAMES))
async def test_the_filename_is_quoted_or_percent_encoded(ctx, case: str) -> None:
    factory, entity_id = ctx
    async with factory() as db:
        response = await artifacts.download_artifact(
            entity_id, "k", case, disposition="attachment", access=ADMIN, db=db
        )
    assert response.headers["content-disposition"] == FILENAMES[case][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["inline", "attachment"])
async def test_an_uploaded_page_cannot_run_scripts_on_the_platform_origin(ctx, disposition: str) -> None:
    factory, entity_id = ctx
    async with factory() as db:
        response = await artifacts.download_artifact(
            entity_id, "k", "page", disposition=disposition, access=ADMIN, db=db
        )
    assert response.media_type == "text/html"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers.get("content-security-policy") == ("sandbox" if disposition == "inline" else None)
