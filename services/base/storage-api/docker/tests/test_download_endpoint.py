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
