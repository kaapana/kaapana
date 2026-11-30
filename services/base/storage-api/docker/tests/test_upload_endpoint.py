import asyncio
import json
import logging
import threading
import time
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from app.main import app
from app.models import S3Locator
from app.services.backends.base import StorageError
from conftest import DCM4CHEE, ENTITY, MINIO, PROJECT, ScriptedBackend, dicom_file
from fastapi.testclient import TestClient
from tokens import admin_headers, token

pytestmark = pytest.mark.usefixtures("stores", "data_api", "locations")

_URL = f"/v1/entities/{ENTITY}/upload"
_PREFIX = f"{PROJECT}/{ENTITY}/"


def _descriptor(**kw) -> dict:
    return {"descriptor": json.dumps(kw)}


def _upload(entity_id=ENTITY, files=(("model.bin", b"weights"),), headers=None, **descriptor):
    return TestClient(app, raise_server_exceptions=False).post(
        f"/v1/entities/{entity_id}/upload",
        data=_descriptor(**descriptor),
        files=[("files", (name, content, "application/octet-stream")) for name, content in files],
        headers=admin_headers() if headers is None else headers,
    )


def _registry(**minio) -> dict:
    return {"default_upload_store": "minio", "stores": [{**MINIO, **minio}, DCM4CHEE]}


def test_upload_writes_under_the_layout_and_records_one_folder_location(s3, locations) -> None:
    resp = _upload(files=[("model.bin", b"weights"), ("weights/layer1.bin", b"L1")])

    assert resp.status_code == 200
    location = {"store": "minio", "locator": {"key": _PREFIX, "is_prefix": True}}
    assert resp.json() == location
    assert s3.objects == {f"{_PREFIX}model.bin": b"weights", f"{_PREFIX}weights/layer1.bin": b"L1"}
    assert locations == [SimpleNamespace(entity_id=UUID(ENTITY), store_id="minio", locator=location["locator"])]


def test_upload_file_unit_records_the_object(s3, locations) -> None:
    resp = _upload(files=[("../../report.txt", b"x")], unit="file", store="minio")

    assert resp.status_code == 200
    assert resp.json() == {"store": "minio", "locator": {"key": f"{_PREFIX}report.txt", "is_prefix": False}}
    assert list(s3.objects) == [f"{_PREFIX}report.txt"]
    assert [row.locator for row in locations] == [{"key": f"{_PREFIX}report.txt", "is_prefix": False}]


def test_upload_twice_records_the_location_once(locations) -> None:
    assert _upload().status_code == _upload().status_code == 200

    assert len(locations) == 1


def test_upload_that_fails_records_no_location(stores, locations) -> None:
    ScriptedBackend(stores, _refuse(502))

    assert _upload().status_code == 502
    assert locations == []


@pytest.mark.parametrize("header", ["x-forwarded-access-token", "Authorization"])
def test_upload_looks_the_entity_up_with_the_caller_token(data_api, header) -> None:
    sent = token(admin=True)
    assert _upload(headers={header: f"Bearer {sent}" if header == "Authorization" else sent}).status_code == 200

    [lookup] = data_api.requests
    assert lookup.url == f"http://data-api.services.svc/v1/entities/{ENTITY}?metadata_keys=permissions"
    assert lookup.headers.get("x-forwarded-access-token") == sent


def test_upload_for_an_unknown_entity_is_404_before_anything_is_written(s3, locations) -> None:
    resp = _upload(entity_id="00000000-0000-4000-8000-000000000000")

    assert (resp.status_code, resp.json()) == (404, {"detail": "Entity 00000000-0000-4000-8000-000000000000 not found"})
    assert (s3.calls, locations) == ([], [])


@pytest.mark.parametrize("answer", [httpx.Response(503), httpx.ConnectError("refused")], ids=["5xx", "unreachable"])
def test_upload_data_api_failure_is_502(monkeypatch, s3, answer) -> None:
    import functools

    from app.services import entities
    from data_api import DataClient

    def handle(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    monkeypatch.setattr(entities, "DataClient", functools.partial(DataClient, transport=httpx.MockTransport(handle)))

    assert _upload().status_code == 502
    assert s3.calls == []


def test_upload_entity_id_must_be_a_uuid() -> None:
    assert _upload(entity_id="not-a-uuid").status_code == 422


@pytest.mark.parametrize(
    "descriptor, status, detail",
    [
        ({"store": "nowhere"}, 400, "Unknown store 'nowhere'"),
        ({"store": "dcm4chee"}, 400, "Store 'dcm4chee' is read-only"),
        ({"store": "archive"}, 400, "Store 'archive' is read-only"),
        ({"store": "minio", "immutable": True}, 400, "Store 'minio' keeps no immutable objects"),
    ],
)
def test_upload_store_must_take_the_upload(install_stores, s3, locations, descriptor, status, detail) -> None:
    install_stores(
        {
            "default_upload_store": "minio",
            "stores": [{**MINIO, "immutability": "never"}, DCM4CHEE, {**MINIO, "id": "archive", "layout": None}],
        }
    )

    resp = _upload(**descriptor)

    assert (resp.status_code, resp.json()["detail"]) == (status, detail)
    assert (s3.calls, locations) == ([], [])


@pytest.mark.parametrize(
    "projects, status", [("*", 200), ([PROJECT], 200), (["6c1b0f4e-0000-4000-8000-000000000000"], 403)]
)
def test_upload_only_to_a_store_serving_the_entity_project(install_stores, s3, projects, status) -> None:
    install_stores(_registry(projects=projects))

    resp = _upload()

    assert resp.status_code == status
    if status == 403:
        assert resp.json()["detail"] == "Store 'minio' does not serve the entity's project"
        assert s3.calls == []


@pytest.mark.parametrize(
    "layout, metadata, status",
    [
        ("{project_id}/{entity_id}/{path}", {}, 200),
        ("{entity_id}/{metadata.series.modality}/{path}", {"series": {"modality": "CT"}}, 200),
        ("{entity_id}/{metadata.series.modality}/{path}", {}, 400),
        ("{entity_id}/{metadata.series.modality}/{path}", {"series": {"modality": ".."}}, 400),
    ],
)
def test_upload_layout_value_missing_or_unsafe_is_400(install_stores, data_api, s3, layout, metadata, status) -> None:
    install_stores(_registry(layout=layout))
    entity_id = data_api.add(**metadata)

    resp = _upload(entity_id=entity_id)

    assert resp.status_code == status
    if status == 200:
        modality = metadata.get("series", {}).get("modality")
        assert list(s3.objects) == [
            f"{entity_id}/{modality}/model.bin" if modality else f"{PROJECT}/{entity_id}/model.bin"
        ]
    else:
        assert s3.calls == []


def test_upload_entity_without_project_is_400_for_a_layout_that_needs_it(data_api, s3) -> None:
    resp = _upload(entity_id=data_api.add(project=None))

    assert (resp.status_code, resp.json()["detail"]) == (
        400,
        "The entity has no value for layout variable {project_id}",
    )
    assert s3.calls == []


@pytest.mark.parametrize("layout", ["{project_short_id}/{entity_id}/{path}", "{project_id}/{entity_id}/{path}"])
def test_upload_asks_aii_for_the_short_project_id_only_when_the_layout_uses_it(install_stores, data_api, s3, layout):
    install_stores(_registry(layout=layout))

    assert _upload().status_code == 200

    uses = "project_short_id" in layout
    assert data_api.short_id_lookups == ([PROJECT] if uses else [])
    assert list(s3.objects) == [f"{PROJECT[:8] if uses else PROJECT}/{ENTITY}/model.bin"]


@pytest.mark.parametrize(
    "layout, keys",
    [
        ("{project_short_id}/{entity_id}/{path}", ["permissions"]),
        (
            "{entity_id}/{metadata.series.modality}/{metadata.study.site}/{metadata.series.date}/{path}",
            ["permissions", "series", "study"],
        ),
    ],
)
def test_upload_asks_data_api_only_for_the_metadata_it_reads(install_stores, data_api, s3, layout, keys) -> None:
    install_stores(_registry(layout=layout))
    entity_id = data_api.add(series={"modality": "CT", "date": "2026"}, study={"site": "x"}, other={"a": "b"})

    assert _upload(entity_id=entity_id).status_code == 200
    assert data_api.metadata_keys == [keys]


@pytest.mark.parametrize(
    "immutability, immutable, marked",
    [("optional", False, False), ("optional", True, True), ("always", False, True), ("never", False, False)],
)
def test_upload_marks_objects_immutable(install_stores, s3, immutability, immutable, marked) -> None:
    install_stores(_registry(immutability=immutability))

    assert _upload(immutable=immutable).status_code == 200

    assert s3.metadata == {f"{_PREFIX}model.bin": {"kaapana-immutable": "true"} if marked else {}}


def test_upload_never_overwrites_an_immutable_object(s3, locations) -> None:
    assert _upload(immutable=True).status_code == 200

    resp = _upload(files=[("model.bin", b"other")])

    assert (resp.status_code, resp.json()["detail"]) == (409, f"Object {_PREFIX}model.bin is immutable")
    assert s3.objects == {f"{_PREFIX}model.bin": b"weights"}
    assert len(locations) == 1  # only the first upload's


def test_upload_overwrites_a_mutable_object(s3) -> None:
    assert _upload().status_code == 200
    assert _upload(files=[("model.bin", b"other")]).status_code == 200

    assert s3.objects == {f"{_PREFIX}model.bin": b"other"}


def _small_parts(monkeypatch) -> None:
    """Store parts of 10 bytes, so a file of a few dozen bytes goes multipart; the request cap stays as it is."""
    from app.config import Settings
    from app.services.backends import s3 as s3_backend

    monkeypatch.setattr(s3_backend, "_MIN_PART_SIZE", 10)
    settings = Settings(max_upload_bytes=1000)
    monkeypatch.setattr(s3_backend, "get_settings", lambda: settings)


@pytest.mark.parametrize("size", [7, 25], ids=["one-put", "multipart"])
def test_upload_repeated_after_its_location_was_not_recorded_records_it(monkeypatch, s3, locations, size) -> None:
    """The immutable file is written, then recording the location fails; the repeat sends the same file."""
    import app.api.v1 as api

    _small_parts(monkeypatch)
    record, failures = api.add_location, [ConnectionError("database unreachable")]

    async def add_location(*args):
        if failures:
            raise failures.pop()
        await record(*args)

    monkeypatch.setattr(api, "add_location", add_location)
    files = [("model.bin", bytes(range(size)))]

    assert _upload(files=files, immutable=True).status_code == 500
    assert locations == []
    resp = _upload(files=files, immutable=True)

    assert resp.status_code == 200
    assert [row.locator for row in locations] == [{"key": _PREFIX, "is_prefix": True}]
    assert s3.objects == {f"{_PREFIX}model.bin": bytes(range(size))}


def test_upload_repeated_after_an_abort_completes_a_folder_of_immutable_files(monkeypatch, s3, locations) -> None:
    _small_parts(monkeypatch)
    files = [("s.bin", b"s" * 7), ("a.bin", b"a" * 25), ("b.bin", b"b" * 25)]
    sent = b"".join(_file_head(name) + data + b"\r\n" for name, data in files[:2])
    body = _field("descriptor", b'{"immutable": true}') + sent + _file_head("b.bin") + b"b" * 5

    assert _post_streamed(body).status_code == 400  # the body ends inside b.bin
    assert (sorted(s3.objects), locations) == ([f"{_PREFIX}a.bin", f"{_PREFIX}s.bin"], [])
    written = len(s3.calls)
    resp = _upload(files=files, immutable=True)

    assert resp.status_code == 200
    assert s3.calls[written:] == [
        ("CreateMultipartUpload", f"{_PREFIX}b.bin"),
        ("CompleteMultipartUpload", f"{_PREFIX}b.bin"),
    ]
    assert s3.objects == {f"{_PREFIX}{name}": data for name, data in files}
    assert [row.locator for row in locations] == [{"key": _PREFIX, "is_prefix": True}]


_STUDY, _SERIES = "1.2.826.0.1.7", "1.2.826.0.1.7.1"
_INSTANCES = [(f"series/{n}.dcm", dicom_file(_STUDY, _SERIES, f"{_SERIES}.{n}")) for n in (1, 2)]


def _with_pacs_uploads(install_stores) -> None:
    install_stores({"default_upload_store": "minio", "stores": [MINIO, {**DCM4CHEE, "uploads": True}]})


@pytest.mark.parametrize(
    "descriptor, detail",
    [
        ({"unit": "file"}, "Store 'dcm4chee' takes no uploads of unit 'file'"),
        ({"immutable": True}, "Store 'dcm4chee' keeps no immutable objects"),
    ],
)
def test_upload_to_a_pacs_store_is_one_series_the_pacs_keeps_as_it_decides(
    install_stores, pacs, locations, descriptor, detail
) -> None:
    _with_pacs_uploads(install_stores)

    resp = _upload(files=_INSTANCES, store="dcm4chee", **descriptor)

    assert (resp.status_code, resp.json()["detail"]) == (400, detail)
    assert (pacs.posts, locations) == ([], [])


def test_upload_to_a_pacs_store_stows_the_instances_and_records_their_series(
    install_stores, data_api, pacs, locations
) -> None:
    _with_pacs_uploads(install_stores)

    resp = _upload(files=_INSTANCES, store="dcm4chee")

    location = {"store": "dcm4chee", "locator": {"study_uid": _STUDY, "series_uid": _SERIES}}
    assert (resp.status_code, resp.json()) == (200, location)
    assert data_api.metadata_keys == [["permissions"]]
    assert pacs.instances() == [data for _, data in _INSTANCES]
    assert locations == [SimpleNamespace(entity_id=UUID(ENTITY), store_id="dcm4chee", locator=location["locator"])]


def test_upload_to_a_pacs_store_repeated_succeeds(install_stores, pacs, locations) -> None:
    """dcm4chee answers 200 for an instance it holds already, so a repeat after a failure completes the series."""
    _with_pacs_uploads(install_stores)

    assert [_upload(files=_INSTANCES, store="dcm4chee").status_code for _ in range(2)] == [200, 200]

    assert len(pacs.posts) == 4
    assert len(locations) == 1


def test_upload_to_a_pacs_store_that_answers_with_a_redirect_is_502(install_stores, pacs, locations) -> None:
    """A proxy in front of the PACS redirecting to a login page: no instance was stored."""
    _with_pacs_uploads(install_stores)
    pacs.status = 302

    resp = _upload(files=_INSTANCES, store="dcm4chee")

    assert (resp.status_code, resp.json()["detail"]) == (502, "DICOMweb STOW-RS answered HTTP 302")
    assert locations == []


@pytest.mark.parametrize(
    "second, detail",
    [
        (b"no DICOM", "b.dcm is no DICOM file with a study and a series instance UID"),
        (
            dicom_file(_STUDY, f"{_SERIES}9", f"{_SERIES}9.1"),
            f"b.dcm is not in the series of the upload's first file, {_SERIES}",
        ),
    ],
    ids=["not-dicom", "other-series"],
)
def test_upload_to_a_pacs_store_refuses_a_file_of_no_or_another_series_with_422(
    install_stores, pacs, locations, second, detail
) -> None:
    _with_pacs_uploads(install_stores)
    [(_, first), _] = _INSTANCES

    resp = _upload(files=[("a.dcm", first), ("b.dcm", second)], store="dcm4chee")

    assert (resp.status_code, resp.json()["detail"]) == (422, detail)
    assert pacs.instances() == [first]  # the PACS keeps what was sent before
    assert locations == []


def _refuse(status):
    def store(prefix, unit, immutable, files):
        raise StorageError(status, "store failed")

    return store


def test_upload_maps_storage_error_to_its_status(stores) -> None:
    # A backend StorageError (e.g. an S3 AccessDenied -> 403) must surface as that 4xx, not as FastAPI's default 500.
    ScriptedBackend(stores, _refuse(403))

    resp = _upload()

    assert (resp.status_code, resp.json()["detail"]) == (403, "store failed")


@pytest.mark.parametrize("status, logged", [(502, True), (403, False)])
def test_upload_logs_only_store_side_failures(stores, caplog, status, logged) -> None:
    ScriptedBackend(stores, _refuse(status))
    with caplog.at_level(logging.WARNING, logger="app.api.v1"):
        resp = _upload()

    assert resp.status_code == status
    warnings = [r for r in caplog.records if r.name == "app.api.v1" and r.levelno == logging.WARNING]
    assert bool(warnings) is logged


@pytest.mark.parametrize(
    "descriptor", ['{"store": "minio", "bucket": "b"}', '{"unit": "files"}', '{"immutable": "maybe"}', "not-json"]
)
def test_upload_rejects_invalid_descriptor(s3, descriptor) -> None:
    resp = TestClient(app, headers=admin_headers()).post(
        _URL, data={"descriptor": descriptor}, files=[("files", ("f.bin", b"x"))]
    )

    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("Invalid descriptor")
    assert s3.calls == []


def _limit(monkeypatch, max_upload_bytes: int) -> None:
    from app.config import Settings

    settings = Settings(max_upload_bytes=max_upload_bytes)
    monkeypatch.setattr("app.api.v1.get_settings", lambda: settings, raising=False)


_BOUNDARY = "b0undary"
_HEADERS = {"content-type": f"multipart/form-data; boundary={_BOUNDARY}", "x-forwarded-access-token": token(admin=True)}


def _field(name: str, value: bytes) -> bytes:
    return f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value + b"\r\n"


def _file_head(filename: str) -> bytes:
    return f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; filename="{filename}"\r\n\r\n'.encode()


_DESCRIPTOR = _field("descriptor", b'{"store":"minio"}')
_END = f"\r\n--{_BOUNDARY}--\r\n".encode()


class _ReadingBackend(ScriptedBackend):
    """Reads every file in 64 KiB steps, recording each step and how the upload ended."""

    def __init__(self, stores, fail_after: int = 0):
        super().__init__(stores)
        self.first_bytes = threading.Event()
        self.read = 0
        self.outcome = None
        self.fail_after = fail_after

    def store(self, prefix, unit, immutable, files):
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
        return S3Locator(key=prefix, is_prefix=True)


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
            return await client.post(_URL, content=body() if callable(body) else body, headers=headers)

    return _within(_run, seconds)


def test_upload_reaches_the_store_while_the_body_is_still_arriving(stores) -> None:
    backend = _ReadingBackend(stores)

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


def test_upload_without_content_length_is_counted_against_the_cap(monkeypatch, stores) -> None:
    backend = _ReadingBackend(stores)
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


def test_upload_over_the_declared_cap_never_reaches_the_store(monkeypatch, stores) -> None:
    backend = _ReadingBackend(stores)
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
def test_upload_cap_boundary(monkeypatch, stores, framing, over, status) -> None:
    _ReadingBackend(stores)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * 1000 + _END
    _limit(monkeypatch, len(body) - over)

    async def chunks():
        for i in range(0, len(body), 100):
            yield body[i : i + 100]

    resp = _post_streamed(body if framing == "content-length" else chunks)

    assert resp.status_code == status


@pytest.mark.parametrize("over, status", [(0, 200), (1, 400)], ids=["at-the-cap", "one-byte-over"])
def test_upload_descriptor_size_boundary(stores, over, status) -> None:
    from app.services.upload import _MAX_FIELD_BYTES

    _ReadingBackend(stores)
    descriptor = b'{"store":"minio"}'
    descriptor += b" " * (_MAX_FIELD_BYTES + over - len(descriptor))

    resp = _post_streamed(_field("descriptor", descriptor) + _file_head("model.bin") + b"x" + _END)

    assert resp.status_code == status


def test_upload_skips_other_fields_without_buffering_them(stores) -> None:
    backend = _ReadingBackend(stores)
    from app.services.upload import _MAX_FIELD_BYTES

    others = _field("note", b"n" * (_MAX_FIELD_BYTES + 1)) + b"".join(_field(f"f{i}", b"v" * 1000) for i in range(100))

    resp = _post_streamed(others + _DESCRIPTOR + others + _file_head("model.bin") + b"x" + _END)

    assert resp.status_code == 200
    assert backend.read == 1


def test_upload_answers_when_the_store_fails_while_the_queue_is_full(stores) -> None:
    backend = _ReadingBackend(stores, fail_after=1)

    async def chunks():
        yield _DESCRIPTOR + _file_head("model.bin")
        for _ in range(200):  # many more than the queue to the store thread holds
            yield b"x" * (1 << 16)
        yield _END

    resp = _post_streamed(chunks, seconds=5)

    assert resp.status_code == 502
    assert backend.outcome == "StorageError"


def test_uploads_beyond_the_limit_wait_and_leave_threads_for_other_requests(monkeypatch, stores, locations) -> None:
    import anyio

    release = threading.Event()
    stored: list = []

    def slow_store(prefix, unit, immutable, files):
        stored.append([reader.read() for _name, reader in files])
        release.wait(10)
        return S3Locator(key=prefix, is_prefix=True)

    def fetch(locator):
        yield "f.bin", 1, iter([b"x"])

    ScriptedBackend(stores, slow_store, fetch)
    locations.append(SimpleNamespace(entity_id=UUID(ENTITY), store_id="minio", locator={"key": "k"}))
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
            uploads = [asyncio.ensure_future(client.post(_URL, content=body, headers=_HEADERS)) for _ in "ab"]
            await asyncio.sleep(0.2)
            uploads.append(asyncio.ensure_future(client.post(_URL, content=chunks(), headers=_HEADERS)))
            await asyncio.sleep(0.5)
            health = await asyncio.wait_for(client.get("/v1/health"), 2)
            download = await asyncio.wait_for(
                client.post("/v1/download", json={"entity_ids": [ENTITY]}, headers=admin_headers()), 2
            )
            running, pulled_while_waiting = len(stored), len(pulled)
            release.set()
            answers = await asyncio.gather(*uploads)
        return health, download, running, pulled_while_waiting, answers

    health, download, running, pulled_while_waiting, answers = _within(scenario, 15)

    assert (health.status_code, download.status_code) == (200, 200)
    assert b"f.bin" in download.content
    assert running == 1  # the other two wait for the slot
    assert pulled_while_waiting == 0  # a waiting upload reads none of its file data
    assert [answer.status_code for answer in answers] == [200, 200, 200]
    assert stored[-1] == [b"x" * (50 << 16)]


def test_upload_that_gets_no_slot_in_time_is_answered_503_and_none_of_its_files_is_read(monkeypatch, stores) -> None:
    import anyio

    release = threading.Event()
    stored: list = []

    def slow_store(prefix, unit, immutable, files):
        stored.append([reader.read() for _name, reader in files])
        release.wait(10)
        return S3Locator(key=prefix, is_prefix=True)

    ScriptedBackend(stores, slow_store)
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
            holder = asyncio.ensure_future(client.post(_URL, content=body, headers=_HEADERS))
            await asyncio.sleep(0.2)
            refused = await client.post(_URL, content=chunks(), headers=_HEADERS)
            release.set()
            answers = [await holder, await client.post(_URL, content=body, headers=_HEADERS)]
        return refused, answers, slot.borrowed_tokens

    refused, answers, borrowed = _within(scenario, 5)

    assert (refused.status_code, refused.headers["retry-after"]) == (503, "60")
    assert refused.json() == {"detail": "All upload slots are busy"}
    assert pulled == []
    assert [answer.status_code for answer in answers] == [200, 200]
    assert stored == [[b"x"], [b"x"]]  # the holder and the upload after it: the slot was not lost
    assert borrowed == 0


@pytest.mark.parametrize("ending, status", [("client-leaves", 499), ("over-the-cap", 413), ("client-stalls", 408)])
def test_upload_that_ends_early_keeps_finished_files_and_aborts_the_one_in_flight(
    monkeypatch, s3, ending, status
) -> None:
    from app.config import Settings
    from app.services.backends import s3 as s3_backend

    client = s3
    monkeypatch.setattr(s3_backend, "_MIN_PART_SIZE", 64 << 10)
    settings = Settings(max_upload_bytes=1000)  # parts of _MIN_PART_SIZE
    monkeypatch.setattr(s3_backend, "get_settings", lambda: settings)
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
            "path": _URL,
            "raw_path": _URL.encode(),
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
    assert client.objects == {f"{_PREFIX}a.bin": b"a" * 100}
    assert client.uploads == {}
    assert ("AbortMultipartUpload", f"{_PREFIX}b.bin") in client.calls
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


@pytest.mark.parametrize("waiting", [False, True], ids=["while-writing", "while-waiting-for-a-slot"])
def test_upload_cancelled_at_shutdown_keeps_finished_files_and_aborts_the_one_in_flight(
    monkeypatch, s3, waiting
) -> None:
    import anyio
    from app.config import Settings
    from app.services.backends import s3 as s3_backend

    client = s3
    monkeypatch.setattr(s3_backend, "_MIN_PART_SIZE", 64 << 10)
    settings = Settings(max_upload_bytes=1000)  # parts of _MIN_PART_SIZE
    monkeypatch.setattr(s3_backend, "get_settings", lambda: settings)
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
            request = asyncio.ensure_future(http.post(_URL, content=chunks(), headers=_HEADERS))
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
        assert client.objects == {f"{_PREFIX}a.bin": b"a" * 100}
        assert ("AbortMultipartUpload", f"{_PREFIX}b.bin") in client.calls


def test_upload_contract_is_in_the_api_docs() -> None:
    path = app.openapi()["paths"]["/v1/entities/{entity_id}/upload"]
    schema = path["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]

    assert set(schema["properties"]) == {"descriptor", "files"}
    assert schema["required"] == ["descriptor", "files"]


def test_part_reader_fills_each_read_across_chunks() -> None:
    from app.services.upload import _PartReader

    events = [b"a" * 64, b"b" * 64, b"c" * 64, None]
    reader = _PartReader(lambda: events.pop(0))

    assert reader.read(150) == b"a" * 64 + b"b" * 64 + b"c" * 22
    assert reader.read() == b"c" * 42
    assert reader.read(10) == b""


def test_upload_store_failure_mid_stream_keeps_its_status(stores) -> None:
    _ReadingBackend(stores, fail_after=1 << 20)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * (4 << 20) + _END

    resp = _post_streamed(body)

    assert resp.status_code == 502
    assert resp.json()["detail"] == "Object store request failed"


def test_upload_needs_the_descriptor_before_the_files(stores) -> None:
    _ReadingBackend(stores)
    body = _file_head("model.bin") + b"x\r\n" + _DESCRIPTOR[:-2] + _END

    resp = _post_streamed(body)

    assert resp.status_code == 422
    assert resp.json()["detail"] == "The descriptor field must come before the files"


def test_upload_truncated_body_aborts_the_store_write(stores) -> None:
    backend = _ReadingBackend(stores)
    body = _DESCRIPTOR + _file_head("model.bin") + b"x" * (1 << 20)  # no closing boundary

    resp = _post_streamed(body)

    assert resp.status_code == 400
    assert backend.outcome == "UploadAborted"


def test_upload_client_disconnect_aborts_the_store_write(stores) -> None:
    backend = _ReadingBackend(stores)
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
        "path": _URL,
        "raw_path": _URL.encode(),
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
def test_upload_stalled_client_gets_408_and_releases_the_store_write(monkeypatch, stores, head, outcome) -> None:
    backend = _ReadingBackend(stores)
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
