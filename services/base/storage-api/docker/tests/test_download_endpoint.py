import asyncio
import io
import tarfile
import threading
import time
import zipfile
from contextlib import contextmanager

import httpx
import pytest
from app.api.v1 import download
from app.main import app
from app.models import DownloadRequest
from app.services.backends.base import StorageBackend, StorageError
from fastapi.testclient import TestClient


class _FakeBackend(StorageBackend):
    store_type = "s3"

    def fetch(self, coordinate, access_token):
        # Echo a single canned file; no network. Surface the token so we can
        # assert it was forwarded if needed.
        yield "model.bin", 7, iter([b"weights"])


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        "app.api.v1.get_backend",
        lambda store_type: _FakeBackend() if store_type in ("s3", "pacs") else None,
    )
    return TestClient(app)


def test_health(client) -> None:
    assert client.get("/v1/health").json() == {"status": "ok"}


def test_download_tar_groups_files_by_item_id(client) -> None:
    body = {
        "items": [
            {
                "id": "entity-1",
                "coordinates": [{"type": "s3", "bucket": "b", "key": "k/model.bin"}],
            }
        ],
        "format": "tar",
    }
    resp = client.post("/v1/download", json=body)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-tar")
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        assert tar.getnames() == ["entity-1/model.bin"]
        assert tar.extractfile("entity-1/model.bin").read() == b"weights"


def test_download_forwards_access_token(monkeypatch) -> None:
    captured: dict = {}

    class _CaptureBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            captured["token"] = access_token
            yield "f.bin", 1, iter([b"x"])

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _CaptureBackend())
    client = TestClient(app)
    body = {"items": [{"id": "e", "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}]}

    resp = client.post("/v1/download", json=body, headers={"x-forwarded-access-token": "tok-1"})
    assert resp.status_code == 200 and resp.content
    assert captured["token"] == "tok-1"

    resp = client.post("/v1/download", json=body, headers={"Authorization": "Bearer tok-2"})
    assert resp.status_code == 200 and resp.content
    assert captured["token"] == "tok-2"


def test_download_rejects_unsupported_coordinate_type(client, monkeypatch) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: None)
    body = {
        "items": [{"id": "e", "coordinates": [{"type": "url", "url": "http://x/y"}]}],
        "format": "tar",
    }
    resp = client.post("/v1/download", json=body)
    assert resp.status_code == 400


_S3_BODY = {"items": [{"id": "e", "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}]}
_PACS_BODY = {
    "items": [
        {"id": "e", "coordinates": [{"type": "pacs", "pacs_id": "http://pacs", "study_uid": "s", "series_uid": "se"}]}
    ]
}


@pytest.mark.parametrize("status", [401, 403, 404, 502])
def test_download_maps_store_failure_before_streaming(monkeypatch, status) -> None:
    class _RefusingBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            raise StorageError(status, "store refused")
            yield  # a generator, lazy like the real backends

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _RefusingBackend())
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/download", json=_S3_BODY, headers={"x-forwarded-access-token": "tok"})

    assert resp.status_code == status
    assert resp.json() == {"detail": "store refused"}


@pytest.mark.parametrize("body", [_S3_BODY, _PACS_BODY], ids=["s3", "pacs"])
def test_download_without_token_is_401(monkeypatch, body) -> None:
    requests = pytest.importorskip("requests")
    sent: list = []
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: sent.append(args))
    monkeypatch.setattr(requests, "Session", lambda *args, **kwargs: sent.append(args))

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/download", json=body)

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Missing access token"
    assert sent == []


def test_download_rejects_pacs_coordinate_without_series_uid() -> None:
    body = {"items": [{"id": "e", "coordinates": [{"type": "pacs", "pacs_id": "http://pacs", "study_uid": "s"}]}]}
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/download", json=body, headers={"x-forwarded-access-token": "tok"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "PACS download requires a series_uid"


def test_download_prefetches_only_the_first_member(monkeypatch) -> None:
    events: list = []

    def _chunks(name):
        events.append(f"{name} read")
        yield name.encode()

    class _RecordingBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            for name in ("a", "b"):
                events.append(f"{name} opened")
                yield name, 1, _chunks(name)

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _RecordingBackend())
    response = download(DownloadRequest.model_validate(_S3_BODY), x_forwarded_access_token="tok", authorization=None)
    assert events == ["a opened"]

    async def _drain() -> bytes:
        return b"".join([chunk async for chunk in response.body_iterator])

    with tarfile.open(fileobj=io.BytesIO(asyncio.run(_drain())), mode="r") as tar:
        assert tar.getnames() == ["e/a", "e/b"]
    assert events == ["a opened", "a read", "b opened", "b read"]


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_without_members_is_an_empty_archive(monkeypatch, format) -> None:
    class _EmptyBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            yield from ()

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _EmptyBackend())
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/download", json={**_S3_BODY, "format": format}, headers={"x-forwarded-access-token": "tok"})

    assert resp.status_code == 200
    if format == "tar":
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert tar.getnames() == []
    else:
        assert zipfile.ZipFile(io.BytesIO(resp.content)).namelist() == []


@contextmanager
def _serve(asgi_app):
    uvicorn = pytest.importorskip("uvicorn")
    server = uvicorn.Server(uvicorn.Config(asgi_app, host="127.0.0.1", port=0, ws="none", log_config=None))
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


def test_download_mid_stream_failure_aborts_body(monkeypatch) -> None:
    # Once 200 is sent, a later member's failure must cut the body short, never end the archive cleanly.
    class _FailingAfterOneBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            yield "good.bin", 4, iter([b"good"])
            raise StorageError(502, "Object store request failed")

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _FailingAfterOneBackend())
    with _serve(app) as base_url, httpx.Client(trust_env=False) as client:
        with client.stream("POST", f"{base_url}/v1/download", json=_S3_BODY) as resp:
            assert resp.status_code == 200
            with pytest.raises(httpx.RemoteProtocolError):
                resp.read()


def _names_backend(names: list):
    class _NamesBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            for name in names:
                yield name, 1, iter([b"x"])

    return _NamesBackend()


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
def test_download_rejects_unsafe_first_member_name(monkeypatch, relpath, format) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _names_backend([relpath]))
    resp = TestClient(app, raise_server_exceptions=False).post("/v1/download", json={**_S3_BODY, "format": format})

    assert resp.status_code == 400
    assert resp.json()["detail"] == f"Unsafe archive member name {'e/' + relpath!r}"


@pytest.mark.parametrize(
    "item_id",
    ["..", "../x", "/abs", "", "e/", "a//b", "./e", "a\x00b", "..\x00x", "..\\x", "\\x", "C:\\x", "C:x", "C:", "z:"],
)
def test_download_rejects_unsafe_item_id_before_any_store_call(monkeypatch, item_id) -> None:
    fetched: list = []

    class _RecordingBackend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            fetched.append(coordinate)
            yield "f", 1, iter([b"x"])

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _RecordingBackend())
    body = {
        "items": [
            {"id": "ok", "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]},
            {"id": item_id, "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]},
        ]
    }
    resp = TestClient(app, raise_server_exceptions=False).post("/v1/download", json=body)

    assert resp.status_code == 400
    assert resp.json()["detail"] == f"Unsafe archive member name {item_id!r}"
    assert fetched == []


@pytest.mark.parametrize("item_id", ["report:final", "ab:c", "a\\b"])
def test_download_keeps_item_ids_with_inner_colons_and_backslashes(monkeypatch, item_id) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _names_backend(["f.bin"]))
    body = {"items": [{"id": item_id, "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}]}
    resp = TestClient(app).post("/v1/download", json=body)

    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        assert tar.getnames() == [f"{item_id}/f.bin"]


@pytest.mark.parametrize("format", ["tar", "zip"])
def test_download_keeps_legitimate_member_names(monkeypatch, format) -> None:
    item_id = "3f1c2a9e-7b4d-4e8a-9c61-0d2b5f8e7a13"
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
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _names_backend(names))
    body = {"items": [{"id": item_id, "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}], "format": format}
    resp = TestClient(app).post("/v1/download", json=body)

    assert resp.status_code == 200
    expected = [f"{item_id}/{name}" for name in names]
    if format == "tar":
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
            assert tar.getnames() == expected
    else:
        assert zipfile.ZipFile(io.BytesIO(resp.content)).namelist() == expected


@pytest.mark.parametrize("bad", ["../evil.dcm", "evil\x00b", "..\x00evil"])
def test_download_unsafe_later_member_aborts_body(monkeypatch, bad) -> None:
    # After the 200 the only signal left is a cut body; the unsafe name must never reach the wire.
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _names_backend(["good.bin", bad]))
    received = bytearray()
    with _serve(app) as base_url, httpx.Client(trust_env=False) as client:
        with client.stream("POST", f"{base_url}/v1/download", json=_S3_BODY) as resp:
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
def test_download_lets_go_of_the_first_member_when_the_response_lingers(monkeypatch, format) -> None:
    import gc
    import weakref

    import app.api.v1 as api_v1

    streams: list = []

    class _Backend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            stream = _StoreStream(chunks=2)
            streams.append(weakref.ref(stream))
            yield "f.bin", 2 * 1024, stream

    lingering: list = []  # what a reference cycle in the server does to the response
    init = api_v1._ClosingStreamingResponse.__init__

    def keep(self, *args, **kwargs):
        lingering.append(self)
        init(self, *args, **kwargs)

    monkeypatch.setattr(api_v1._ClosingStreamingResponse, "__init__", keep)
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _Backend())
    gc.disable()
    try:
        resp = TestClient(app).post("/v1/download", json={**_S3_BODY, "format": format})
        assert resp.status_code == 200 and lingering
        assert [stream() for stream in streams] == [None]
    finally:
        gc.enable()


@pytest.mark.parametrize("format", ["tar", "zip"])
@pytest.mark.parametrize("leave", ["before-the-first-byte", "inside-the-first-member", "inside-the-second-member"])
def test_download_closes_the_store_stream_when_the_client_leaves(monkeypatch, format, leave) -> None:
    import gc
    import json

    # The streams stay referenced as a reference cycle in the server keeps them: only closing releases them.
    handed: list = []

    class _Backend(StorageBackend):
        store_type = "s3"

        def fetch(self, coordinate, access_token):
            if leave == "inside-the-second-member":
                handed.append(_StoreStream(chunks=3))
                yield "first.bin", 3 * 1024, handed[-1]
            handed.append(_StoreStream())
            yield "big.bin", 1 << 40, handed[-1]

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _Backend())
    body = json.dumps({**_S3_BODY, "format": format}).encode()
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
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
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
