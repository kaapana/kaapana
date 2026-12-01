"""What the storage-api suite runs, by environment.

- No variable set: the unit tests; stores, data-api and the locations are fakes, and the app verifies tokens
  against the OpenID provider ``tests/tokens.py`` serves.
- ``STORAGE_API_TEST_DATABASE_URL``, a migrated Postgres whose role may create databases: the database tests.
- ``CI`` set: a skipped test fails the run.
"""

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

# Make `app` importable whatever directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tokens  # noqa: E402
from app.auth import get_token_verifier  # noqa: E402
from app.config import get_settings  # noqa: E402

DB_URL = os.environ.get("STORAGE_API_TEST_DATABASE_URL")
PROJECT = "6c1b0f4e-2d4a-4f3e-9b5a-1c2d3e4f5a6b"
ENTITY = "3f1c2a9e-7b4d-4e8a-9c61-0d2b5f8e7a13"
MINIO = {
    "id": "minio",
    "type": "s3",
    "endpoint_url": "http://minio:9000",
    "bucket": "kaapana-data",
    "access_key": "access-key-7f3a",
    "secret_key": "secret-key-7f3a",
    "layout": "{project_id}/{entity_id}/{path}",
}
DCM4CHEE = {"id": "dcm4chee", "type": "pacs", "dicomweb_url": "http://pacs/rs"}
REGISTRY = {"default_upload_store": "minio", "stores": [MINIO, DCM4CHEE]}


@pytest.fixture(scope="session", autouse=True)
def openid_provider() -> str:
    """The discovery URL the app verifies tokens against."""
    with tokens.serve() as url:
        get_settings().openid_config_url = url
        get_token_verifier.cache_clear()
        yield url


def _skips(config: pytest.Config) -> list:
    return config.pluginmanager.get_plugin("terminalreporter").stats.get("skipped", [])


def pytest_sessionfinish(session: pytest.Session) -> None:
    # CI installs every requirement and sets every variable, so a skip there means one went missing.
    if os.environ.get("CI") and session.exitstatus == pytest.ExitCode.OK and _skips(session.config):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    if os.environ.get("CI") and (skips := _skips(config)):
        reasons = "; ".join(sorted({report.longrepr[-1].removeprefix("Skipped: ") for report in skips}))
        terminalreporter.write_line(f"CI fails on skips: {len(skips)} skipped ({reasons})", red=True)


@pytest.fixture
def s3(monkeypatch):
    """The fake S3 client every S3 store built in the test talks to."""
    from app.services.backends import s3 as s3_backend
    from test_backends import _FakeS3

    client = _FakeS3()
    monkeypatch.setattr(s3_backend, "_s3_client", lambda store: client)
    return client


@pytest.fixture
def install_stores(s3):
    """Serve the endpoints from the stores of a registry given as a dict."""
    from app.main import app
    from app.registry import StoreRegistry
    from app.services.backends import build_stores, get_stores

    def install(registry: dict):
        stores = build_stores(StoreRegistry.model_validate(registry))
        app.dependency_overrides[get_stores] = lambda: stores
        return stores

    yield install
    app.dependency_overrides.pop(get_stores, None)


@pytest.fixture
def stores(install_stores):
    return install_stores(REGISTRY)


def dicom_file(study: str, series: str, sop: str, pixels: bytes = b"\0" * 64) -> bytes:
    """A DICOM file (Part 10) of one instance in ``series`` of ``study``."""
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID = SecondaryCaptureImageStorage, sop
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset = Dataset()
    dataset.file_meta = meta
    dataset.SOPClassUID, dataset.SOPInstanceUID = SecondaryCaptureImageStorage, sop
    dataset.StudyInstanceUID, dataset.SeriesInstanceUID = study, series
    dataset.BitsAllocated = 8
    dataset.PixelData = pixels
    buffer = io.BytesIO()
    dataset.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


class FakePacs:
    """STOW-RS behind ``requests.Session``: takes each POSTed body a chunk at a time, as requests sends it, and
    answers ``status`` with ``answer``; dcm4chee answers 200 also for an instance it holds already."""

    def __init__(self) -> None:
        self.posts: list = []
        self.status, self.answer = 200, {}
        self.on_chunk = lambda chunk: None

    def __enter__(self) -> "FakePacs":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def post(self, url, data, headers, timeout, allow_redirects=True):
        import requests

        body = b""
        for chunk in data:
            self.on_chunk(chunk)
            body += chunk
        self.posts.append((url, headers, body))
        status, answer = self.status, self.answer
        if 300 <= status < 400 and allow_redirects:
            # What requests does: repeat the POST as a GET at the new location, here a login page, and answer that.
            status, answer = 200, {}
        response = requests.Response()
        response.status_code, response._content, response.url = status, json.dumps(answer).encode(), url
        return response

    def instances(self) -> list:
        """The DICOM file in each POST, taken out of its multipart/related body."""
        files = []
        for _url, headers, body in self.posts:
            content_type, boundary = headers["Content-Type"].rsplit("; boundary=", 1)
            assert content_type == 'multipart/related; type="application/dicom"'
            head = f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode()
            tail = f"\r\n--{boundary}--\r\n".encode()
            assert body.startswith(head) and body.endswith(tail)
            files.append(body[len(head) : -len(tail)])
        return files


@pytest.fixture
def pacs(monkeypatch) -> FakePacs:
    """The fake DICOMweb endpoint every PACS store built in the test stores to."""
    import requests

    fake = FakePacs()
    monkeypatch.setattr(requests, "Session", lambda: fake)
    return fake


class ScriptedBackend:
    """Takes the place of the minio store's backend, with its configuration and the ``store``/``fetch`` given."""

    def __init__(self, stores, store=None, fetch=None) -> None:
        from app.models import S3Locator

        self.locator_model = S3Locator
        self.config = stores.backends["minio"].config
        stores.backends["minio"] = self
        self._store, self._fetch = store, fetch

    def store(self, prefix, unit, immutable, files):
        return self._store(prefix, unit, immutable, files)

    def fetch(self, locator):
        return self._fetch(locator)


class FakeDataApi:
    """data-api's entity lookup and ``id in`` query behind the real client, each answering only the metadata keys
    asked for (all without ``metadata_keys``); ``ENTITY`` in ``PROJECT`` is there from the start. It answers every
    caller, whatever the token and ``Project`` header: what storage-api checks itself stays visible."""

    def __init__(self) -> None:
        self.entities: dict = {}
        self.requests: list = []
        self.metadata_keys: list = []  # the keys each request asked for, None for all
        self.short_id_lookups: list = []
        self.add(entity_id=ENTITY)

    def add(self, entity_id: str | None = None, project: str | None = PROJECT, **metadata) -> str:
        entity_id = entity_id or str(uuid4())
        entries = [] if project is None else [{"key": "permissions", "data": {"project": project, "owner": None}}]
        entries += [{"key": key, "data": data} for key, data in metadata.items()]
        self.entities[entity_id] = {"id": entity_id, "metadata": entries}
        return entity_id

    def _answer(self, entity: dict, keys) -> dict:
        self.metadata_keys.append(keys)
        if keys is None:
            return entity
        return {**entity, "metadata": [entry for entry in entity["metadata"] if entry["key"] in keys]}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if (request.method, request.url.path) == ("POST", "/v1/entities/query"):
            query = json.loads(request.content)
            ids = set(query["where"]["value"])
            # In creation order, as data-api answers.
            found = [entity for entity_id, entity in self.entities.items() if entity_id in ids][: query["limit"]]
            results = [self._answer(entity, query.get("metadata_keys")) for entity in found]
            return httpx.Response(200, json={"results": results, "next_cursor": None, "total_count": len(results)})
        entity = self.entities.get(request.url.path.removeprefix("/v1/entities/"))
        if entity is None:
            return httpx.Response(404, json={"detail": "Entity not found"})
        return httpx.Response(200, json=self._answer(entity, request.url.params.get_list("metadata_keys") or None))

    async def project_short_id(self, project_id: str) -> str:
        self.short_id_lookups.append(project_id)
        return project_id[:8]


@pytest.fixture
def data_api(monkeypatch) -> FakeDataApi:
    """The fake behind the client the app shares."""
    from app.services import entities
    from data_api import shared_http_client

    api = FakeDataApi()
    monkeypatch.setattr(entities, "_http", shared_http_client(httpx.MockTransport(api.handle)))
    monkeypatch.setattr(entities, "project_short_id", api.project_short_id)
    return api


class ListSession:
    """The database session of the endpoints while the locations are kept in a list: closing it is all it does."""

    async def close(self) -> None:
        pass


@pytest.fixture
def locations(monkeypatch):
    """The recorded locations, kept in this list instead of the database."""
    from app.db.session import get_async_db
    from app.main import app

    rows: list = []

    async def add_location(session, entity_id, store_id, locator):
        row = SimpleNamespace(entity_id=entity_id, store_id=store_id, locator=locator)
        if row not in rows:
            rows.append(row)

    async def list_locations(session, entity_ids):
        return [row for row in rows if row.entity_id in set(entity_ids)]

    async def get_location(session, entity_id, location_id):
        return next(
            (row for row in rows if (row.entity_id, getattr(row, "id", None)) == (entity_id, location_id)), None
        )

    monkeypatch.setattr("app.api.v1.add_location", add_location)
    monkeypatch.setattr("app.api.v1.list_locations", list_locations)
    monkeypatch.setattr("app.api.v1.helpers.list_locations", list_locations)
    monkeypatch.setattr("app.api.v1.get_location", get_location)
    app.dependency_overrides[get_async_db] = ListSession
    yield rows
    app.dependency_overrides.pop(get_async_db, None)


@pytest.fixture
def db():
    """Sessions on the migrated Postgres, also for the endpoints; no pool, as each test client runs its own loop."""
    if not DB_URL:
        pytest.skip("set STORAGE_API_TEST_DATABASE_URL (migrated Postgres) to run the database tests")
    from app.db.session import get_async_db
    from app.main import app
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"), poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_async_db] = get_db
    yield sessions
    app.dependency_overrides.pop(get_async_db, None)
