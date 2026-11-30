"""The locations table on real Postgres: the repository, the endpoints that use it, and the migration.

Skipped unless ``STORAGE_API_TEST_DATABASE_URL`` points at a throwaway Postgres with the migrations applied
whose role may create databases::

    docker run -d --name storage-api-pg -e POSTGRES_USER=kaapanauser -e POSTGRES_PASSWORD=kaapanapassword \\
        -p 5447:5432 postgres:18.4-alpine
    (cd services/base/storage-api/docker && \\
        DATABASE_URL=postgresql://kaapanauser:kaapanapassword@localhost:5447/kaapanauser alembic upgrade head)
    STORAGE_API_TEST_DATABASE_URL=postgresql://kaapanauser:kaapanapassword@localhost:5447/kaapanauser \\
        pytest services/base/storage-api/docker/tests
"""

from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from app.main import app
from app.services.locations import add_location, get_location, list_locations
from conftest import DB_URL, ENTITY
from fastapi.testclient import TestClient
from tokens import admin_headers

pytestmark = pytest.mark.usefixtures("db", "stores", "data_api")

SERVICE_DIR = Path(__file__).resolve().parents[1]


async def test_recording_a_location_twice_keeps_one_row(db) -> None:
    entity_id = uuid4()
    async with db() as session:
        for _ in range(2):
            await add_location(session, entity_id, "minio", {"key": "p/e/", "is_prefix": True})
        rows = await list_locations(session, [entity_id])

    assert [(row.entity_id, row.store_id, row.locator) for row in rows] == [
        (entity_id, "minio", {"key": "p/e/", "is_prefix": True})
    ]


async def test_recording_a_location_again_makes_it_the_newest(db) -> None:
    """A prefix written again after another one, as when the entity moves to another project and back."""
    entity_id = uuid4()
    first, other = {"key": "p/e/", "is_prefix": True}, {"key": "q/e/", "is_prefix": True}
    async with db() as session:
        for locator in (first, other, first):
            await add_location(session, entity_id, "minio", locator)
        listed = await list_locations(session, [entity_id])

    assert [row.locator for row in listed] == [other, first]


async def test_locations_are_listed_for_more_entities_than_a_statement_takes_parameters(db) -> None:
    entity_id = uuid4()
    async with db() as session:
        await add_location(session, entity_id, "minio", {"key": "a", "is_prefix": False})
        listed = await list_locations(session, [uuid4() for _ in range(40_000)] + [entity_id])

    assert [row.entity_id for row in listed] == [entity_id]


async def test_locations_are_listed_for_the_entities_asked_oldest_first(db) -> None:
    first, second, other = uuid4(), uuid4(), uuid4()
    async with db() as session:
        await add_location(session, first, "minio", {"key": "a", "is_prefix": False})
        await add_location(session, other, "minio", {"key": "o", "is_prefix": False})
        await add_location(session, first, "dcm4chee", {"study_uid": "1.2", "series_uid": "1.2.3"})
        await add_location(session, second, "minio", {"key": "a", "is_prefix": False})
        listed = await list_locations(session, [first, second])

    assert [(row.entity_id, row.store_id) for row in listed] == [
        (first, "minio"),
        (first, "dcm4chee"),
        (second, "minio"),
    ]


def _client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False, headers=admin_headers())


def test_register_and_list_locations(data_api) -> None:
    entity_id = data_api.add()
    url = f"/v1/entities/{entity_id}/locations"
    folder = {"store": "minio", "locator": {"key": "ingest/series-1", "is_prefix": True}}
    series = {"store": "dcm4chee", "locator": {"study_uid": "1.2", "series_uid": "1.2.3"}}

    answers = [_client().post(url, json=location) for location in (folder, folder, series)]

    normalised = {"store": "minio", "locator": {"key": "ingest/series-1/", "is_prefix": True}}
    assert [(answer.status_code, answer.json()) for answer in answers] == [
        (200, normalised),
        (200, normalised),
        (200, series),
    ]
    listed = _client().get(url).json()
    # Both stores have download precedence 0: newest first.
    assert [{"store": item["store"], "locator": item["locator"]} for item in listed] == [series, normalised]
    assert [(item["type"], item["download_precedence"]) for item in listed] == [("pacs", 0), ("s3", 0)]
    assert data_api.metadata_keys == [["permissions"]] * 4


@pytest.mark.parametrize(
    "location, status, detail",
    [
        ({"store": "nowhere", "locator": {"key": "k"}}, 400, "Unknown store 'nowhere'"),
        ({"store": "minio", "locator": {"study_uid": "1.2", "series_uid": "1.2.3"}}, 422, "Invalid locator"),
        ({"store": "dcm4chee", "locator": {"key": "k"}}, 422, "Invalid locator"),
        ({"store": "dcm4chee", "locator": {"study_uid": "1.2", "series_uid": "../x"}}, 422, "Invalid locator"),
        ({"store": "minio", "locator": {"key": ""}}, 422, "Invalid locator"),
    ],
)
def test_register_refuses_a_locator_the_store_cannot_take(location, status, detail) -> None:
    resp = _client().post(f"/v1/entities/{ENTITY}/locations", json=location)

    assert resp.status_code == status
    assert resp.json()["detail"].startswith(detail)


@pytest.mark.parametrize("method", ["get", "post"])
def test_locations_of_an_unknown_entity_are_404(db, method) -> None:
    entity_id = uuid4()
    url = f"/v1/entities/{entity_id}/locations"
    kwargs = {"json": {"store": "minio", "locator": {"key": "k"}}} if method == "post" else {}

    resp = getattr(_client(), method)(url, **kwargs)

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {entity_id} not found"})

    async def recorded() -> list:
        async with db() as session:
            return await list_locations(session, [entity_id])

    assert asyncio.run(recorded()) == []


def test_uploaded_bytes_are_recorded_and_downloaded_by_entity(data_api, s3) -> None:
    entity_id = data_api.add()
    files = [("files", ("model.bin", b"weights")), ("files", ("sub/layer.bin", b"L1"))]

    upload = _client().post(f"/v1/entities/{entity_id}/upload", data={"descriptor": "{}"}, files=files)
    listed = _client().get(f"/v1/entities/{entity_id}/locations")
    download = _client().post("/v1/download", json={"entity_ids": [entity_id]})

    assert upload.status_code == 200
    assert [{"store": item["store"], "locator": item["locator"]} for item in listed.json()] == [upload.json()]
    with tarfile.open(fileobj=io.BytesIO(download.content), mode="r") as tar:
        assert {name: tar.extractfile(name).read() for name in tar.getnames()} == {
            f"{entity_id}/model.bin": b"weights",
            f"{entity_id}/sub/layer.bin": b"L1",
        }


async def test_a_location_is_got_only_by_its_own_entity(db) -> None:
    entity_id = uuid4()
    async with db() as session:
        await add_location(session, entity_id, "minio", {"key": "a", "is_prefix": False})
        [row] = await list_locations(session, [entity_id])

        assert (await get_location(session, entity_id, row.id)).locator == {"key": "a", "is_prefix": False}
        assert await get_location(session, uuid4(), row.id) is None
        assert await get_location(session, entity_id, uuid4()) is None


def test_an_uploaded_folder_is_listed_browsed_and_downloaded_by_its_location(data_api, s3) -> None:
    entity_id, other = data_api.add(), data_api.add()
    files = [("files", ("a.json", b"{}")), ("files", ("sub/b.bin", b"BBB"))]
    assert _client().post(f"/v1/entities/{entity_id}/upload", data={"descriptor": "{}"}, files=files).status_code == 200

    [location] = _client().get(f"/v1/entities/{entity_id}/locations").json()
    url = f"/v1/entities/{entity_id}/locations/{location['id']}"
    listed = _client().get(f"{url}/files")
    file = _client().get(f"{url}/files/sub/b.bin")
    archive = _client().get(f"{url}/download")

    assert set(location) == {"id", "store", "locator", "type", "download_precedence", "created_at"}
    assert listed.json() == [
        {"path": "a.json", "size": 2, "readable": True},
        {"path": "sub/b.bin", "size": 3, "readable": True},
    ]
    assert (file.status_code, file.content) == (200, b"BBB")
    assert zipfile.ZipFile(io.BytesIO(archive.content)).namelist() == [f"{entity_id}/a.json", f"{entity_id}/sub/b.bin"]
    assert _client().get(f"/v1/entities/{other}/locations/{location['id']}/files").status_code == 404


def _idle_in_transaction() -> int:
    """The connections to the test database that hold a transaction open without a statement running."""
    import asyncpg

    async def count() -> int:
        connection = await asyncpg.connect(DB_URL)
        try:
            return await connection.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
            )
        finally:
            await connection.close()

    return asyncio.run(count())


@pytest.mark.parametrize(
    "endpoint, method",
    [("files", "list_files"), ("files/a.json", "open_file"), ("download", "fetch"), (None, "fetch")],
    ids=["files", "file", "location-download", "download"],
)
def test_no_connection_idles_in_a_transaction_while_the_store_is_called(stores, data_api, s3, endpoint, method):
    """A store call can take minutes (PACS); connections held meanwhile starve the pool."""
    entity_id = data_api.add()
    files = [("files", ("a.json", b"{}"))]
    assert _client().post(f"/v1/entities/{entity_id}/upload", data={"descriptor": "{}"}, files=files).status_code == 200
    [location] = _client().get(f"/v1/entities/{entity_id}/locations").json()
    backend = stores.backends["minio"]
    call = getattr(backend, method)
    idle: list = []

    def counted(*args):
        idle.append(_idle_in_transaction())
        return call(*args)

    setattr(backend, method, counted)
    if endpoint is None:
        resp = _client().post("/v1/download", json={"entity_ids": [entity_id]})
    else:
        resp = _client().get(f"/v1/entities/{entity_id}/locations/{location['id']}/{endpoint}")

    assert (resp.status_code, idle) == (200, [0])


def _sql(url: str, statement: str) -> None:
    import asyncpg

    async def run() -> None:
        connection = await asyncpg.connect(url)
        try:
            await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(run())


def _alembic(url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=SERVICE_DIR,
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
    )


def test_migrations_run_from_an_empty_database_and_back() -> None:
    name = f"migrations_{uuid4().hex[:12]}"
    _sql(DB_URL, f'CREATE DATABASE "{name}"')
    try:
        url = urlsplit(DB_URL)._replace(path=f"/{name}").geturl()
        _alembic(url, "upgrade", "head")
        _sql(url, "INSERT INTO locations (entity_id, store_id, locator) VALUES (gen_random_uuid(), 'minio', '{}')")
        _alembic(url, "downgrade", "base")
        _alembic(url, "upgrade", "head")
    finally:
        _sql(DB_URL, f'DROP DATABASE "{name}" WITH (FORCE)')
