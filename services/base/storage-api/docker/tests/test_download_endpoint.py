import asyncio
import io
import json
import tarfile
import threading
import time
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from app.api.v1 import download
from app.main import app
from app.models import DownloadRequest
from app.services.backends.base import StorageError
from conftest import ENTITY, MINIO, PROJECT, ListSession, ScriptedBackend
from fastapi.testclient import TestClient
from tokens import admin_access, admin_headers, token

pytestmark = pytest.mark.usefixtures("stores", "data_api", "locations")

_BODY = {"entity_ids": [ENTITY]}
_TOKEN = token(admin=True)


def _client(**kwargs) -> TestClient:
    return TestClient(app, headers=admin_headers(), **kwargs)


def _located(locations, entity_id=ENTITY, store="minio", **locator) -> None:
    locations.append(SimpleNamespace(entity_id=UUID(entity_id), store_id=store, locator=locator or {"key": "k"}))


def _serving(stores, locations, fetch):
    """``ENTITY`` with one location whose bytes ``fetch`` yields."""
    ScriptedBackend(stores, fetch=fetch)
    _located(locations)


def _names(names: list):
    def fetch(locator):
        for name in names:
            yield name, 1, iter([b"x"])

    return fetch


def test_health() -> None:
    assert TestClient(app).get("/v1/health").json() == {"status": "ok"}


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_streams_every_location_of_the_entities_in_request_order(s3, data_api, locations, format) -> None:
    other = data_api.add()
    s3.objects = {"p/e/model.bin": b"weights", "p/e/sub/layer.bin": b"L1", "p/o/report.txt": b"report"}
    _located(locations, other, key="p/o/report.txt", is_prefix=False)
    _located(locations, key="p/e/", is_prefix=True)

    resp = _client().post("/v1/download", json={"entity_ids": [ENTITY, other], "format": format})

    assert resp.status_code == 200
    expected = {f"{ENTITY}/model.bin": b"weights", f"{ENTITY}/sub/layer.bin": b"L1", f"{other}/report.txt": b"report"}
    if format == "tar":
        assert resp.headers["content-type"].startswith("application/x-tar")
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert {name: tar.extractfile(name).read() for name in tar.getnames()} == expected
            assert tar.getnames() == list(expected)
    else:
        archive = zipfile.ZipFile(io.BytesIO(resp.content))
        assert {name: archive.read(name) for name in archive.namelist()} == expected
        assert archive.namelist() == list(expected)


def test_download_names_uploaded_files_by_their_path(s3, locations) -> None:
    for path in ("a/x", "b/x"):
        resp = _client().post(
            f"/v1/entities/{ENTITY}/upload", data={"descriptor": '{"unit": "file"}'}, files=[("files", (path, path))]
        )
        assert resp.status_code == 200

    resp = _client().post("/v1/download", json=_BODY)

    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        assert {name: tar.extractfile(name).read() for name in tar.getnames()} == {
            f"{ENTITY}/b/x": b"b/x",
            f"{ENTITY}/a/x": b"a/x",
        }


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_takes_a_name_from_the_newest_location_that_has_it(s3, locations, format) -> None:
    s3.objects = {"p/e/x": b"older", "p/e/y": b"y", "q/e/x": b"newer"}
    _located(locations, key="p/e/", is_prefix=True)
    _located(locations, key="q/e/x", is_prefix=False)

    resp = _client().post("/v1/download", json={**_BODY, "format": format})

    expected = {f"{ENTITY}/x": b"newer", f"{ENTITY}/y": b"y"}
    if format == "tar":
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert tar.getnames() == list(expected)
            assert {name: tar.extractfile(name).read() for name in tar.getnames()} == expected
    else:
        archive = zipfile.ZipFile(io.BytesIO(resp.content))
        assert archive.namelist() == list(expected)
        assert {name: archive.read(name) for name in archive.namelist()} == expected
    assert set(s3.closed) == {"p/e/x", "p/e/y", "q/e/x"}  # the skipped duplicate's GET is released too


def _ranked(install_stores, **precedences) -> list:
    """S3 stores of these ids and download precedences on the one fake S3; returns the ids of the stores whose
    ``fetch`` is called, in call order."""
    ranked = [{**MINIO, "id": store_id, "download_precedence": rank} for store_id, rank in precedences.items()]
    stores = install_stores({"default_upload_store": "minio", "stores": [MINIO, *ranked]})
    fetched: list = []
    for store_id in precedences:
        backend = stores.backends[store_id]

        def fetch(locator, store_id=store_id, fetch=backend.fetch):
            fetched.append(store_id)
            return fetch(locator)

        backend.fetch = fetch
    return fetched


def _members(resp) -> dict:
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        return {name: tar.extractfile(name).read() for name in tar.getnames()}


_IN_A_AND_B = {"a/1/x": b"a", "a/1/w": b"a", "b/1/x": b"b", "b/1/y": b"b"}


@pytest.mark.parametrize("newer", ["a", "b"])
def test_download_reads_only_the_stores_of_the_highest_precedence(s3, install_stores, locations, newer) -> None:
    fetched = _ranked(install_stores, a=10, b=0)
    s3.objects = _IN_A_AND_B
    for store in ("a", "b") if newer == "b" else ("b", "a"):
        _located(locations, store=store, key=f"{store}/1/", is_prefix=True)

    resp = _client().post("/v1/download", json=_BODY)

    assert _members(resp) == {f"{ENTITY}/x": b"a", f"{ENTITY}/w": b"a"}
    assert fetched == ["a"]


def test_download_merges_stores_of_equal_precedence_newest_location_first(s3, install_stores, locations) -> None:
    fetched = _ranked(install_stores, a=5, b=5)
    s3.objects = _IN_A_AND_B
    _located(locations, store="a", key="a/1/", is_prefix=True)
    _located(locations, store="b", key="b/1/", is_prefix=True)

    resp = _client().post("/v1/download", json=_BODY)

    assert _members(resp) == {f"{ENTITY}/x": b"b", f"{ENTITY}/y": b"b", f"{ENTITY}/w": b"a"}
    assert fetched == ["b", "a"]


def test_download_takes_the_top_stores_of_each_entity_on_its_own(s3, install_stores, data_api, locations) -> None:
    fetched = _ranked(install_stores, a=10, b=0)
    other = data_api.add()
    s3.objects = {"a/1/x": b"a", "b/1/x": b"b", "b/2/y": b"b"}
    _located(locations, store="a", key="a/1/", is_prefix=True)
    _located(locations, store="b", key="b/1/", is_prefix=True)
    _located(locations, other, store="b", key="b/2/", is_prefix=True)

    resp = _client().post("/v1/download", json={"entity_ids": [ENTITY, other]})

    assert _members(resp) == {f"{ENTITY}/x": b"a", f"{other}/y": b"b"}
    assert fetched == ["a", "b"]


def test_download_releases_the_database_session_before_streaming(stores, locations) -> None:
    """A session held for the whole stream keeps a pooled connection idle in a transaction."""
    from app.db.session import get_async_db

    events: list = []

    async def session():
        try:
            yield ListSession()
        finally:
            events.append("session closed")

    def chunks():
        events.append("streamed")
        yield b"x"

    def fetch(locator):
        yield "f.bin", 1, chunks()

    _serving(stores, locations, fetch)
    app.dependency_overrides[get_async_db] = session

    assert _client().post("/v1/download", json=_BODY).status_code == 200
    assert events == ["session closed", "streamed"]


def test_download_takes_each_entity_once(stores, data_api, locations) -> None:
    _serving(stores, locations, _names(["f.bin"]))

    resp = _client().post("/v1/download", json={"entity_ids": [ENTITY, ENTITY]})

    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        assert tar.getnames() == [f"{ENTITY}/f.bin"]
    assert len(data_api.requests) == 1


@pytest.mark.parametrize(
    "headers, token",
    [({"x-forwarded-access-token": _TOKEN}, _TOKEN), ({"Authorization": f"Bearer {_TOKEN}"}, _TOKEN)],
)
def test_download_looks_the_entities_up_with_the_caller_token(data_api, headers, token) -> None:
    resp = TestClient(app).post("/v1/download", json=_BODY, headers=headers)

    assert resp.status_code == 200
    [lookup] = data_api.requests
    assert lookup.headers.get("x-forwarded-access-token") == token


def test_download_looks_the_entities_up_in_one_query(data_api) -> None:
    ids = [data_api.add() for _ in range(3)][::-1] + [ENTITY]  # not in creation order

    resp = _client().post("/v1/download", json={"entity_ids": ids})

    assert resp.status_code == 200
    [query] = data_api.requests
    assert (query.method, str(query.url)) == ("POST", "http://data-api.services.svc/v1/entities/query")
    where = {"type": "filter", "field": "id", "op": "in", "value": ids}
    assert json.loads(query.content) == {"where": where, "limit": 4, "metadata_keys": ["permissions"]}


def test_download_queries_data_api_in_chunks(monkeypatch, data_api) -> None:
    monkeypatch.setattr("app.services.entities._QUERY_LIMIT", 2)
    ids = [ENTITY] + [data_api.add() for _ in range(4)]

    resp = _client().post("/v1/download", json={"entity_ids": ids})

    assert resp.status_code == 200
    queries = [json.loads(request.content) for request in data_api.requests]
    assert [(query["where"]["value"], query["limit"]) for query in queries] == [
        (ids[:2], 2),
        (ids[2:4], 2),
        (ids[4:], 1),
    ]


def test_home_projects_come_by_entity_id_in_request_order(data_api) -> None:
    from app.services.entities import home_projects

    projects = [PROJECT, None, "0b1e2f3a-4b5c-4d6e-8f70-112233445566"]
    ids = [UUID(data_api.add(project=project)) for project in projects]

    found = asyncio.run(home_projects(ids[::-1], admin_access()))

    assert list(found.items()) == list(zip(ids[::-1], projects[::-1]))


def test_download_of_no_entities_is_an_empty_archive_without_asking_data_api(data_api) -> None:
    resp = _client().post("/v1/download", json={"entity_ids": []})

    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        assert tar.getnames() == []
    assert data_api.requests == []


_UNKNOWN = "00000000-0000-4000-8000-000000000000"


@pytest.mark.parametrize(
    "ids",
    [[_UNKNOWN, ENTITY], [ENTITY, _UNKNOWN], [ENTITY, "00000000-0000-4000-8000-00000000000f", _UNKNOWN]],
    ids=["unknown-first", "unknown-last", "two-unknown"],
)
def test_download_of_an_unknown_entity_is_404_before_any_store_call(stores, locations, ids) -> None:
    fetched: list = []

    def fetch(locator):
        fetched.append(locator)
        yield "f", 1, iter([b"x"])

    _serving(stores, locations, fetch)

    resp = _client(raise_server_exceptions=False).post("/v1/download", json={"entity_ids": ids})

    first_unknown = next(entity_id for entity_id in ids if entity_id != ENTITY)
    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {first_unknown} not found"})
    assert fetched == []


@pytest.mark.parametrize(
    "answer, status, detail",
    [
        (httpx.Response(403), 403, "Data API answered 403"),
        (httpx.Response(503), 502, "Data API answered 503"),
        (httpx.ConnectError("refused"), 502, "Data API unreachable"),
    ],
    ids=["4xx", "5xx", "unreachable"],
)
def test_download_data_api_failure_keeps_a_4xx_and_is_502_otherwise(monkeypatch, answer, status, detail) -> None:
    import functools

    from app.services import entities
    from data_api import DataClient

    def handle(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    monkeypatch.setattr(entities, "DataClient", functools.partial(DataClient, transport=httpx.MockTransport(handle)))

    resp = _client(raise_server_exceptions=False).post("/v1/download", json=_BODY)

    assert (resp.status_code, resp.json()) == (status, {"detail": detail})


@pytest.mark.parametrize("entity_id", ["e", "..", "../x", ""])
def test_download_entity_ids_must_be_uuids(entity_id) -> None:
    assert _client().post("/v1/download", json={"entity_ids": [entity_id]}).status_code == 422


def test_download_location_in_a_store_no_longer_configured_is_500_before_streaming(locations) -> None:
    _located(locations, store="retired")

    resp = _client(raise_server_exceptions=False).post("/v1/download", json=_BODY)

    assert (resp.status_code, resp.json()) == (500, {"detail": "Store 'retired' of a location is not configured"})


@pytest.mark.parametrize("status", [401, 403, 404, 502])
def test_download_maps_store_failure_before_streaming(stores, locations, status) -> None:
    def fetch(locator):
        raise StorageError(status, "store refused")
        yield  # a generator, lazy like the real backends

    _serving(stores, locations, fetch)
    resp = _client(raise_server_exceptions=False).post("/v1/download", json=_BODY)

    assert resp.status_code == status
    assert resp.json() == {"detail": "store refused"}


def test_download_prefetches_only_the_first_member(stores, locations) -> None:
    events: list = []

    def _chunks(name):
        events.append(f"{name} read")
        yield name.encode()

    def fetch(locator):
        for name in ("a", "b"):
            events.append(f"{name} opened")
            yield name, 1, _chunks(name)

    _serving(stores, locations, fetch)

    async def scenario():
        response = await download(DownloadRequest.model_validate(_BODY), admin_access(), ListSession(), stores)
        answered = list(events)
        return answered, b"".join([chunk async for chunk in response.body_iterator])

    answered, body = asyncio.run(scenario())

    assert answered == ["a opened"]
    with tarfile.open(fileobj=io.BytesIO(body), mode="r") as tar:
        assert tar.getnames() == [f"{ENTITY}/a", f"{ENTITY}/b"]
    assert events == ["a opened", "a read", "b opened", "b read"]


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_without_members_is_an_empty_archive(format) -> None:
    resp = _client(raise_server_exceptions=False).post("/v1/download", json={**_BODY, "format": format})

    assert resp.status_code == 200
    if format == "tar":
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert tar.getnames() == []
    else:
        assert zipfile.ZipFile(io.BytesIO(resp.content)).namelist() == []


@contextmanager
def _serve(asgi_app):
    uvicorn = pytest.importorskip("uvicorn")
    config = uvicorn.Config(asgi_app, host="127.0.0.1", port=0, ws="none", lifespan="off", log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_download_mid_stream_failure_aborts_body(stores, locations) -> None:
    # Once 200 is sent, a later member's failure must cut the body short, never end the archive cleanly.
    def fetch(locator):
        yield "good.bin", 4, iter([b"good"])
        raise StorageError(502, "Object store request failed")

    _serving(stores, locations, fetch)
    with _serve(app) as base_url, httpx.Client(trust_env=False, headers=admin_headers()) as client:
        with client.stream("POST", f"{base_url}/v1/download", json=_BODY) as resp:
            assert resp.status_code == 200
            with pytest.raises(httpx.RemoteProtocolError):
                resp.read()


@pytest.mark.parametrize("format", ["tar", "zip"])
@pytest.mark.parametrize(
    "relpath",
    [
        "../evil.dcm",
        "a/../../evil.dcm",
        "..",
        "./c",
        "a//b",
        "a/",
        "",
        "a\x00b",
        "..\x00x",
        "..\\evil.dcm",
        "a\\..\\..\\x",
    ],
)
def test_download_rejects_unsafe_first_member_name(stores, locations, relpath, format) -> None:
    _serving(stores, locations, _names([relpath]))
    resp = _client(raise_server_exceptions=False).post("/v1/download", json={**_BODY, "format": format})

    assert resp.status_code == 400
    assert resp.json()["detail"] == f"Unsafe archive member name {f'{ENTITY}/' + relpath!r}"


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_keeps_legitimate_member_names(stores, locations, format) -> None:
    names = [
        "1.2.840.113619.2.55.3.604688119.dcm",
        "a/b/c.bin",
        "a..b/..c",
        "back\\slash",
        "a\\..b\\.\\c",
        "with space.dcm",
        "with space\\back.dcm",
        "report:final.txt",
    ]
    _serving(stores, locations, _names(names))
    resp = _client().post("/v1/download", json={**_BODY, "format": format})

    assert resp.status_code == 200
    expected = [f"{ENTITY}/{name}" for name in names]
    if format == "tar":
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert tar.getnames() == expected
    else:
        assert zipfile.ZipFile(io.BytesIO(resp.content)).namelist() == expected


@pytest.mark.parametrize("bad", ["../evil.dcm", "evil\x00b", "..\x00evil"])
def test_download_unsafe_later_member_aborts_body(stores, locations, bad) -> None:
    # After the 200 the only signal left is a cut body; the unsafe name must never reach the wire.
    _serving(stores, locations, _names(["good.bin", bad]))
    received = bytearray()
    with _serve(app) as base_url, httpx.Client(trust_env=False, headers=admin_headers()) as client:
        with client.stream("POST", f"{base_url}/v1/download", json=_BODY) as resp:
            assert resp.status_code == 200
            with pytest.raises(httpx.RemoteProtocolError):
                for chunk in resp.iter_raw():
                    received += chunk

    assert b"good.bin" in received
    assert b"evil" not in received


class _StoreStream:
    """A member's chunks as the S3 backend hands them out: ``close()`` releases the GET, also before a chunk."""

    def __init__(self, chunks=None):
        self.left, self.pulled, self.closed = chunks, 0, False

    def __iter__(self):
        return self

    def __next__(self):
        if self.left == self.pulled:
            raise StopIteration
        self.pulled += 1
        return b"x" * 1024

    def close(self):
        self.closed = True


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_lets_go_of_the_first_member_when_the_response_lingers(monkeypatch, stores, locations, format) -> None:
    import gc
    import weakref

    import app.api.v1 as api_v1

    streams: list = []

    def fetch(locator):
        stream = _StoreStream(chunks=2)
        streams.append(weakref.ref(stream))
        yield "f.bin", 2 * 1024, stream

    lingering: list = []  # what a reference cycle in the server does to the response
    init = api_v1._ClosingStreamingResponse.__init__

    def keep(self, *args, **kwargs):
        lingering.append(self)
        init(self, *args, **kwargs)

    monkeypatch.setattr(api_v1._ClosingStreamingResponse, "__init__", keep)
    _serving(stores, locations, fetch)
    gc.disable()
    try:
        resp = _client().post("/v1/download", json={**_BODY, "format": format})
        assert resp.status_code == 200 and lingering
        assert [stream() for stream in streams] == [None]
    finally:
        gc.enable()


@pytest.mark.parametrize("format", ["tar", "zip"])
@pytest.mark.parametrize("leave", ["before-the-first-byte", "inside-the-first-member", "inside-the-second-member"])
def test_download_closes_the_store_stream_when_the_client_leaves(stores, locations, format, leave) -> None:
    import gc
    import json

    # The streams stay referenced as a reference cycle in the server keeps them: only closing releases them.
    handed: list = []

    def fetch(locator):
        if leave == "inside-the-second-member":
            handed.append(_StoreStream(chunks=3))
            yield "first.bin", 3 * 1024, handed[-1]
        handed.append(_StoreStream())
        yield "big.bin", 1 << 40, handed[-1]

    _serving(stores, locations, fetch)
    body = json.dumps({**_BODY, "format": format}).encode()
    started = asyncio.Event()
    if leave == "before-the-first-byte":
        started.set()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # what uvicorn reports
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/download",
        "raw_path": b"/v1/download",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"authorization", admin_headers()["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("s", 80),
    }
    requests = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if requests:
            return requests.pop()
        await started.wait()
        return {"type": "http.disconnect"}

    member = 2 if leave == "inside-the-second-member" else 1

    async def send(message):
        if message["type"] == "http.response.body" and len(handed) == member and handed[-1].pulled:
            started.set()  # the member the client leaves in is being streamed

    gc.disable()
    try:
        asyncio.run(app(scope, receive, send))
    finally:
        gc.enable()

    assert len(handed) == member and [stream.closed for stream in handed] == [True] * member
    assert bool(handed[-1].pulled) is (leave != "before-the-first-byte")
