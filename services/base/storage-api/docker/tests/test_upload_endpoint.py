import asyncio
import io
import json
import logging
import threading
import time

import httpx
import pytest
from app.main import app
from app.models import S3Coordinate
from app.services.backends.base import StorageBackend
from fastapi.testclient import TestClient


class _FakeS3Backend(StorageBackend):
    store_type = "s3"

    def __init__(self):
        self.captured = {}

    def store(self, target, files, access_token):
        materialised = [(name, content.read()) for name, content in files]
        self.captured = {
            "target": target,
            "token": access_token,
            "files": materialised,
        }
        prefix = target.key_prefix or ""
        return [S3Coordinate(bucket=target.bucket, key=f"{prefix}{name}") for name, _ in materialised]


def _descriptor(**kw) -> dict:
    return {"descriptor": json.dumps(kw)}


def test_upload_writes_files_and_returns_coordinates(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="proj", key_prefix="models/run-1/"),
        files=[("files", ("model.bin", b"weights", "application/octet-stream"))],
        headers={"x-forwarded-access-token": "tok-1"},
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "coordinates": [
            {
                "type": "s3",
                "bucket": "proj",
                "key": "models/run-1/model.bin",
                "region": None,
                "endpoint_url": None,
                "is_prefix": False,
            }
        ]
    }
    assert backend.captured["token"] == "tok-1"
    assert backend.captured["files"] == [("model.bin", b"weights")]
    assert backend.captured["target"].bucket == "proj"


def test_upload_forwards_unit_to_backend(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="proj", key_prefix="p/", unit="file"),
        files=[("files", ("report.txt", b"x", "application/octet-stream"))],
        headers={"x-forwarded-access-token": "tok"},
    )

    assert resp.status_code == 200
    assert backend.captured["target"].unit == "file"


def test_upload_forwards_bearer_token(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
        headers={"Authorization": "Bearer tok-2"},
    )
    assert resp.status_code == 200
    assert backend.captured["token"] == "tok-2"


def test_upload_maps_storage_error_to_its_status(monkeypatch) -> None:
    # A backend StorageError (e.g. an S3 AccessDenied -> 403) must surface as
    # that 4xx, not as FastAPI's default 500.
    from app.services.backends.base import StorageError

    class _DenyingBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            raise StorageError(403, "Access Denied.")

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _DenyingBackend())
    client = TestClient(app)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
        headers={"x-forwarded-access-token": "tok"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Access Denied."


@pytest.mark.parametrize("status, logged", [(502, True), (403, False)])
def test_upload_logs_only_store_side_failures(monkeypatch, caplog, status, logged) -> None:
    from app.services.backends.base import StorageError

    class _FailingBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            raise StorageError(status, "store failed")

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _FailingBackend())
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.WARNING, logger="app.api.v1"):
        resp = client.post(
            "/v1/upload",
            data=_descriptor(store="s3", bucket="b"),
            files=[("files", ("f.bin", b"x"))],
            headers={"x-forwarded-access-token": "tok"},
        )

    assert resp.status_code == status
    warnings = [r for r in caplog.records if r.name == "app.api.v1" and r.levelno == logging.WARNING]
    assert bool(warnings) is logged


def test_upload_rejects_unsupported_store(monkeypatch) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: None)
    client = TestClient(app)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 400


def test_upload_rejects_invalid_descriptor() -> None:
    client = TestClient(app)
    # Unknown store discriminator -> validation error -> 422.
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="floppy", path="/dev/null"),
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 422

    # Not even JSON.
    resp = client.post(
        "/v1/upload",
        data={"descriptor": "not-json"},
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 422


def _dicom(**attributes) -> bytes:
    pydicom = pytest.importorskip("pydicom")
    ds = pydicom.Dataset()
    ds.SOPClassUID = pydicom.uid.SecondaryCaptureImageStorage
    ds.SOPInstanceUID = "1.2.3.4.5"
    for keyword, value in attributes.items():
        setattr(ds, keyword, value)
    ds.file_meta = pydicom.dataset.FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


@pytest.mark.parametrize("store", ["s3", "pacs"])
def test_upload_without_token_is_401(monkeypatch, store) -> None:
    requests = pytest.importorskip("requests")
    sent: list = []
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: sent.append(args))
    if store == "s3":
        descriptor, content = _descriptor(store="s3", bucket="b", key_prefix="p/"), b"x"
    else:
        descriptor = _descriptor(store="pacs", pacs_id="http://pacs")
        content = _dicom(StudyInstanceUID="1.2.3", SeriesInstanceUID="1.2.3.4")

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/upload", data=descriptor, files=[("files", ("f.dcm", content))])

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Missing access token"
    assert sent == []


@pytest.mark.parametrize("kind", ["not-dicom", "no-uids"])
def test_upload_rejects_non_dicom_for_pacs_with_400(kind) -> None:
    pytest.importorskip("pydicom")
    content = b"not dicom" if kind == "not-dicom" else _dicom()
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="pacs", pacs_id="http://pacs"),
        files=[("files", ("f.dcm", content))],
        headers={"x-forwarded-access-token": "tok"},
    )
    assert resp.status_code == 400
    assert "not a DICOM instance" in resp.json()["detail"]


def _limit(monkeypatch, max_upload_bytes: int) -> None:
    from app.config import Settings

    settings = Settings(max_upload_bytes=max_upload_bytes)
    monkeypatch.setattr("app.api.v1.get_settings", lambda: settings, raising=False)


_BOUNDARY = "b0undary"
_HEADERS = {"content-type": f"multipart/form-data; boundary={_BOUNDARY}", "x-forwarded-access-token": "tok"}


def _field(name: str, value: bytes) -> bytes:
    return f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value + b"\r\n"


def _file_head(filename: str) -> bytes:
    return f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; filename="{filename}"\r\n\r\n'.encode()


_DESCRIPTOR = _field("descriptor", b'{"store":"s3","bucket":"b","key_prefix":"p/"}')
_END = f"\r\n--{_BOUNDARY}--\r\n".encode()


class _ReadingBackend(StorageBackend):
    """Reads every file in 64 KiB steps, recording each step and how the upload ended."""

    store_type = "s3"

    def __init__(self, fail_after: int = 0):
        self.first_bytes = threading.Event()
        self.read = 0
        self.outcome = None
        self.fail_after = fail_after

    def store(self, target, files, access_token):
        from app.services.backends.base import StorageError

        try:
            for _name, reader in files:
                while chunk := reader.read(1 << 16):
                    self.read += len(chunk)
                    self.first_bytes.set()
                    if self.fail_after and self.read >= self.fail_after:
                        raise StorageError(502, "Object store request failed")
        except Exception as exc:
            self.outcome = type(exc).__name__
            raise
        self.outcome = "complete"
        return []


def _within(make_coro, seconds: float = 10):
    """Run ``make_coro()`` on its own event loop in a daemon thread; a hang or busy loop fails instead of stalling."""
    outcome: dict = {}

    def run():
        try:
            outcome["value"] = asyncio.run(make_coro())
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert outcome, f"no answer within {seconds} s"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _post_streamed(body, headers=_HEADERS, seconds: float = 10) -> httpx.Response:
    """POST ``body`` (bytes, or a function returning an async generator: chunked) straight into the ASGI app."""

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://s") as client:
            return await client.post("/v1/upload", content=body() if callable(body) else body, headers=headers)

    return _within(_run, seconds)


def test_upload_reaches_the_store_while_the_body_is_still_arriving(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)

    async def chunks():
        yield _DESCRIPTOR + _file_head("model.bin") + b"x" * (1 << 20)
        for _ in range(500):  # the rest is sent only once the store has seen the first bytes
            if backend.first_bytes.is_set():
                break
            await asyncio.sleep(0.01)
        else:
            raise TimeoutError("the store saw nothing before the body was complete")
        yield b"y" * (1 << 20) + _END

    resp = _post_streamed(chunks)

    assert resp.status_code == 200
    assert backend.read == 2 << 20
    assert backend.outcome == "complete"


def test_upload_without_content_length_is_counted_against_the_cap(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    _limit(monkeypatch, 3 << 20)

    async def chunks():
        yield _DESCRIPTOR + _file_head("model.bin")
        for _ in range(8):
            yield b"x" * (1 << 20)
        yield _END

    resp = _post_streamed(chunks)

    assert resp.status_code == 413
    assert resp.json()["detail"] == f"Request body exceeds {3 << 20} bytes"
    assert backend.outcome == "UploadAborted"
    assert backend.read < 3 << 20


def test_upload_over_the_declared_cap_never_reaches_the_store(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    head, tail = _DESCRIPTOR + _file_head("model.bin"), b"x" * (2 << 20) + _END
    _limit(monkeypatch, len(head) + len(tail) - 1)

    async def chunks():
        yield head
        yield tail

    resp = _post_streamed(chunks, headers={**_HEADERS, "content-length": str(len(head) + len(tail))})

    assert resp.status_code == 413
    assert backend.outcome is None


@pytest.mark.parametrize("framing", ["content-length", "chunked"])
@pytest.mark.parametrize("over, status", [(0, 200), (1, 413)], ids=["at-the-cap", "one-byte-over"])
def test_upload_cap_boundary(monkeypatch, framing, over, status) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * 1000 + _END
    _limit(monkeypatch, len(body) - over)

    async def chunks():
        for i in range(0, len(body), 100):
            yield body[i : i + 100]

    resp = _post_streamed(body if framing == "content-length" else chunks)

    assert resp.status_code == status


@pytest.mark.parametrize("over, status", [(0, 200), (1, 400)], ids=["at-the-cap", "one-byte-over"])
def test_upload_descriptor_size_boundary(monkeypatch, over, status) -> None:
    from app.services.upload import _MAX_FIELD_BYTES

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _ReadingBackend())
    descriptor = b'{"store":"s3","bucket":"b","key_prefix":"p/"}'
    descriptor += b" " * (_MAX_FIELD_BYTES + over - len(descriptor))

    resp = _post_streamed(_field("descriptor", descriptor) + _file_head("model.bin") + b"x" + _END)

    assert resp.status_code == status


def test_upload_skips_other_fields_without_buffering_them(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    from app.services.upload import _MAX_FIELD_BYTES

    others = _field("note", b"n" * (_MAX_FIELD_BYTES + 1)) + b"".join(_field(f"f{i}", b"v" * 1000) for i in range(100))

    resp = _post_streamed(others + _DESCRIPTOR + others + _file_head("model.bin") + b"x" + _END)

    assert resp.status_code == 200
    assert backend.read == 1


def test_upload_answers_when_the_store_fails_while_the_queue_is_full(monkeypatch) -> None:
    backend = _ReadingBackend(fail_after=1)
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)

    async def chunks():
        yield _DESCRIPTOR + _file_head("model.bin")
        for _ in range(200):  # many more than the queue to the store thread holds
            yield b"x" * (1 << 16)
        yield _END

    resp = _post_streamed(chunks, seconds=5)

    assert resp.status_code == 502
    assert backend.outcome == "StorageError"


def test_uploads_beyond_the_limit_wait_and_leave_threads_for_other_requests(monkeypatch) -> None:
    import anyio

    release = threading.Event()
    stored: list = []

    class _SlowBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            stored.append([reader.read() for _name, reader in files])
            release.wait(10)
            return []

        def fetch(self, coordinate, access_token):
            yield "f.bin", 1, iter([b"x"])

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _SlowBackend())
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" + _END
    pulled: list = []

    async def chunks():
        yield _DESCRIPTOR + _file_head("model.bin")
        for _ in range(50):
            pulled.append(1)
            yield b"x" * (1 << 16)
        yield _END

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        monkeypatch.setattr("app.services.upload._UPLOADS", anyio.CapacityLimiter(1))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://s") as client:
            uploads = [asyncio.ensure_future(client.post("/v1/upload", content=body, headers=_HEADERS)) for _ in "ab"]
            await asyncio.sleep(0.2)
            uploads.append(asyncio.ensure_future(client.post("/v1/upload", content=chunks(), headers=_HEADERS)))
            await asyncio.sleep(0.5)
            health = await asyncio.wait_for(client.get("/v1/health"), 2)
            download = await asyncio.wait_for(
                client.post(
                    "/v1/download",
                    json={"items": [{"id": "e", "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}]},
                ),
                2,
            )
            running, pulled_while_waiting = len(stored), len(pulled)
            release.set()
            answers = await asyncio.gather(*uploads)
        return health, download, running, pulled_while_waiting, answers

    health, download, running, pulled_while_waiting, answers = _within(scenario, 15)

    assert (health.status_code, download.status_code) == (200, 200)
    assert running == 1  # the other two wait for the slot
    assert pulled_while_waiting == 0  # a waiting upload reads none of its file data
    assert [answer.status_code for answer in answers] == [200, 200, 200]
    assert stored[-1] == [b"x" * (50 << 16)]


def test_upload_that_gets_no_slot_in_time_is_answered_503_and_none_of_its_files_is_read(monkeypatch) -> None:
    import anyio

    release = threading.Event()
    stored: list = []

    class _SlowBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            stored.append([reader.read() for _name, reader in files])
            release.wait(10)
            return []

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _SlowBackend())
    monkeypatch.setattr("app.services.upload.SLOT_WAIT_SECONDS", 0.3)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" + _END
    pulled: list = []

    async def chunks():
        yield _DESCRIPTOR + _file_head("late.bin")
        for _ in range(50):
            pulled.append(1)
            yield b"y" * (1 << 16)
        yield _END

    async def scenario():
        slot = anyio.CapacityLimiter(1)
        monkeypatch.setattr("app.services.upload._UPLOADS", slot)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://s") as client:
            holder = asyncio.ensure_future(client.post("/v1/upload", content=body, headers=_HEADERS))
            await asyncio.sleep(0.2)
            refused = await client.post("/v1/upload", content=chunks(), headers=_HEADERS)
            release.set()
            answers = [await holder, await client.post("/v1/upload", content=body, headers=_HEADERS)]
        return refused, answers, slot.borrowed_tokens

    refused, answers, borrowed = _within(scenario, 5)

    assert (refused.status_code, refused.headers["retry-after"]) == (503, "60")
    assert refused.json() == {"detail": "All upload slots are busy"}
    assert pulled == []
    assert [answer.status_code for answer in answers] == [200, 200]
    assert stored == [[b"x"], [b"x"]]  # the holder and the upload after it: the slot was not lost
    assert borrowed == 0


@pytest.mark.parametrize("ending, status", [("client-leaves", 499), ("over-the-cap", 413), ("client-stalls", 408)])
def test_upload_that_ends_early_keeps_finished_files_and_aborts_the_one_in_flight(monkeypatch, ending, status) -> None:
    pytest.importorskip("boto3")
    from app.config import Settings
    from app.services.backends import s3
    from test_backends import _FakeS3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)
    monkeypatch.setattr(s3, "_MIN_PART_SIZE", 64 << 10)
    settings = Settings(max_upload_bytes=1000)  # parts of _MIN_PART_SIZE
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    monkeypatch.setattr("app.services.upload._IDLE_SECONDS", 0.3, raising=False)
    head = _DESCRIPTOR + _file_head("a.bin") + b"a" * 100 + b"\r\n" + _file_head("b.bin")
    sent: list = []

    async def chunks():
        yield head
        for _ in range(5):  # b.bin is in its second part of 64 KiB
            yield b"b" * (20 << 10)
        await asyncio.sleep(5)
        for _ in range(20):
            yield b"b" * (20 << 10)
        yield _END

    if ending == "client-leaves":
        messages = [
            {"type": "http.request", "body": head + b"b" * (100 << 10), "more_body": True},
            {"type": "http.disconnect"},
        ]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/upload",
            "raw_path": b"/v1/upload",
            "query_string": b"",
            "root_path": "",
            "headers": [(k.encode(), v.encode()) for k, v in _HEADERS.items()],
            "client": ("127.0.0.1", 1),
            "server": ("s", 80),
        }

        async def receive():
            return messages.pop(0)

        async def send(message):
            sent.append(message)

        _within(lambda: app(scope, receive, send))
        answered = sent[0]["status"]
    else:
        if ending == "over-the-cap":
            _limit(monkeypatch, len(head) + (90 << 10))
        answered = _post_streamed(chunks).status_code

    assert answered == status
    assert client.objects == {"p/a.bin": b"a" * 100}
    assert client.uploads == {}
    assert ("AbortMultipartUpload", "p/b.bin") in client.calls
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


@pytest.mark.parametrize("waiting", [False, True], ids=["while-writing", "while-waiting-for-a-slot"])
def test_upload_cancelled_at_shutdown_keeps_finished_files_and_aborts_the_one_in_flight(monkeypatch, waiting) -> None:
    pytest.importorskip("boto3")
    import anyio
    from app.config import Settings
    from app.services.backends import s3
    from test_backends import _FakeS3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)
    monkeypatch.setattr(s3, "_MIN_PART_SIZE", 64 << 10)
    settings = Settings(max_upload_bytes=1000)  # parts of _MIN_PART_SIZE
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    pulled: list = []

    async def chunks():
        yield _DESCRIPTOR + _file_head("a.bin") + b"a" * 100 + b"\r\n" + _file_head("b.bin")
        pulled.append(1)
        yield b"b" * (100 << 10)  # b.bin's first part of 64 KiB goes to the store
        await asyncio.Event().wait()  # the client sends nothing more

    async def scenario():
        slot = anyio.CapacityLimiter(1)
        monkeypatch.setattr("app.services.upload._UPLOADS", slot)
        if waiting:
            await slot.acquire()  # another upload holds the only slot
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://s") as http:
            request = asyncio.ensure_future(http.post("/v1/upload", content=chunks(), headers=_HEADERS))
            if waiting:
                await asyncio.sleep(0.3)
            while not waiting and not any(client.uploads.values()):
                await asyncio.sleep(0.01)
            request.cancel()  # what the server does to requests still running at shutdown
            await asyncio.sleep(0.1)
            pulled_while_waiting = len(pulled)
            if waiting:
                slot.release()
            ended = (await asyncio.gather(request, return_exceptions=True))[0]
        return ended, pulled_while_waiting

    ended, pulled_while_waiting = _within(scenario)

    assert isinstance(ended, asyncio.CancelledError)
    assert client.uploads == {}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]
    if waiting:
        assert pulled_while_waiting == 0  # a waiting upload reads none of its files
        assert client.calls == []
    else:
        assert client.objects == {"p/a.bin": b"a" * 100}
        assert ("AbortMultipartUpload", "p/b.bin") in client.calls


def test_upload_contract_is_in_the_api_docs() -> None:
    schema = app.openapi()["paths"]["/v1/upload"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]

    assert set(schema["properties"]) == {"descriptor", "files"}
    assert schema["required"] == ["descriptor", "files"]


def test_part_reader_fills_each_read_across_chunks() -> None:
    from app.services.upload import _PartReader

    events = [b"a" * 64, b"b" * 64, b"c" * 64, None]
    reader = _PartReader(lambda: events.pop(0))

    assert reader.read(150) == b"a" * 64 + b"b" * 64 + b"c" * 22
    assert reader.read() == b"c" * 42
    assert reader.read(10) == b""


def test_upload_store_failure_mid_stream_keeps_its_status(monkeypatch) -> None:
    backend = _ReadingBackend(fail_after=1 << 20)
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * (4 << 20) + _END

    resp = _post_streamed(body)

    assert resp.status_code == 502
    assert resp.json()["detail"] == "Object store request failed"


def test_upload_needs_the_descriptor_before_the_files(monkeypatch) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _ReadingBackend())
    body = _file_head("model.bin") + b"x\r\n" + _DESCRIPTOR[:-2] + _END

    resp = _post_streamed(body)

    assert resp.status_code == 422
    assert resp.json()["detail"] == "The descriptor field must come before the files"


def test_upload_truncated_body_aborts_the_store_write(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * (1 << 20)  # no closing boundary

    resp = _post_streamed(body)

    assert resp.status_code == 400
    assert backend.outcome == "UploadAborted"


def test_upload_client_disconnect_aborts_the_store_write(monkeypatch) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    messages = [
        {"type": "http.request", "body": _DESCRIPTOR + _file_head("model.bin") + b"x" * (1 << 20), "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/upload",
        "raw_path": b"/v1/upload",
        "query_string": b"",
        "root_path": "",
        "headers": [(k.encode(), v.encode()) for k, v in _HEADERS.items()],
        "client": ("127.0.0.1", 1),
        "server": ("s", 80),
    }

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    _within(lambda: app(scope, receive, send))

    assert backend.outcome == "UploadAborted"
    assert sent[0]["status"] == 499


@pytest.mark.parametrize(
    "head, outcome",
    [(_DESCRIPTOR[:20], None), (_DESCRIPTOR + _file_head("model.bin") + b"x" * 1000, "UploadAborted")],
    ids=["before-the-files", "inside-a-file"],
)
def test_upload_stalled_client_gets_408_and_releases_the_store_write(monkeypatch, head, outcome) -> None:
    backend = _ReadingBackend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    monkeypatch.setattr("app.services.upload._IDLE_SECONDS", 0.2, raising=False)

    async def chunks():
        yield head
        await asyncio.sleep(5)  # longer than the test may take: the answer must not wait for the client
        yield _END

    started = time.monotonic()
    resp = _post_streamed(chunks)

    assert resp.status_code == 408
    assert time.monotonic() - started < 3
    assert backend.outcome == outcome
