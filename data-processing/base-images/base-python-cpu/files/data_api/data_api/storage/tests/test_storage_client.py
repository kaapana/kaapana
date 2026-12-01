"""Unit tests for StorageClient — async, no network (httpx.MockTransport).

A MockTransport streams a small in-memory tar, exercising the download
orchestration + completeness check.
"""

import asyncio
import io
import json
import random
import re
import tarfile
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from data_api import StorageClient
from data_api_auth import parse_project_header

E1, E2, E7 = (str(UUID(int=n)) for n in (1, 2, 7))


def _make_tar(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


async def test_download_entities_unpacks_and_groups_by_id(tmp_path):
    # One /v1/download request per entity now (bounded fan-out), each returning a
    # tar scoped to that entity. We verify each request carries a single id and
    # the union materialises under <entity_id>/.
    seen = []
    files_per_id = {E1: (f"{E1}/a.dcm", b"x"), E2: (f"{E2}/model.bin", b"y")}

    def handler(request):
        body = json.loads(request.content)
        assert len(body["entity_ids"]) == 1  # one entity per request
        entity_id = body["entity_ids"][0]
        seen.append(entity_id)
        assert str(request.url).endswith("/v1/download")
        assert request.headers.get("x-forwarded-access-token") == "tok"
        name, content = files_per_id[entity_id]
        return httpx.Response(200, content=_make_tar({name: content}))

    async with StorageClient(
        base_url="http://storage-api.svc",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        await storage.download_entities([E1, E2], tmp_path)

    assert (tmp_path / E1 / "a.dcm").read_bytes() == b"x"
    assert (tmp_path / E2 / "model.bin").read_bytes() == b"y"
    assert set(seen) == {E1, E2}


async def test_download_entities_bounds_concurrency(tmp_path, monkeypatch):
    # The semaphore must cap simultaneous downloads at max_concurrency while still
    # actually running them in parallel.
    ids = [str(UUID(int=i)) for i in range(20)]

    inflight = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_download(entity_ids, output):
        nonlocal inflight, peak
        async with lock:
            inflight += 1
            peak = max(peak, inflight)
        await asyncio.sleep(0.01)
        async with lock:
            inflight -= 1
        return Path(output)

    async with StorageClient(
        base_url="http://s",
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
    ) as storage:
        monkeypatch.setattr(storage, "download", fake_download)
        await storage.download_entities(ids, tmp_path, max_concurrency=5)

    assert peak <= 5
    assert peak > 1  # proves the downloads actually overlapped


async def test_download_entities_fails_loud_on_incomplete(tmp_path):
    # e2's request yields an empty archive -> completeness check must raise.
    def handler(request):
        if json.loads(request.content)["entity_ids"] == [E1]:
            return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))
        return httpx.Response(200, content=_make_tar({}))

    with pytest.raises(RuntimeError, match="Incomplete download"):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E1, E2], tmp_path)


async def test_download_entities_noop_on_empty(tmp_path):
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("storage-api should not be contacted for empty input")

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        out = await storage.download_entities([], tmp_path)
    assert out == tmp_path


async def test_download_entity_retries_on_transport_error(tmp_path):
    # A storage-api restart mid-stream must be retried, not fail the entity.
    calls = {E1: 0}

    def handler(request):
        eid = json.loads(request.content)["entity_ids"][0]
        calls[eid] += 1
        if calls[eid] == 1:
            raise httpx.RemoteProtocolError("peer closed connection", request=request)
        return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))

    async with StorageClient(
        base_url="http://s",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        await storage.download_entities([E1], tmp_path, retry_backoff=0.0)

    assert calls[E1] == 2
    assert (tmp_path / E1 / "a.dcm").read_bytes() == b"x"


async def test_download_entity_retries_on_read_timeout(tmp_path):
    # A peer that stops sending mid-body surfaces as ReadTimeout, a TransportError.
    calls = {E1: 0}

    def handler(request):
        calls[E1] += 1
        if calls[E1] == 1:
            raise httpx.ReadTimeout("no bytes for read_timeout seconds", request=request)
        return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([E1], tmp_path, retry_backoff=0.0)

    assert calls[E1] == 2


def test_storage_client_bounds_connect_and_read_timeouts():
    storage = StorageClient(base_url="http://s")
    t = storage._client.timeout
    assert (t.connect, t.read, t.write) == (10.0, 120.0, 3600)


async def test_download_entity_retries_on_retryable_status(tmp_path):
    # A 503 (in _RETRY_STATUS) is retried.
    calls = {E1: 0}

    def handler(request):
        eid = json.loads(request.content)["entity_ids"][0]
        calls[eid] += 1
        if calls[eid] == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([E1], tmp_path, retry_backoff=0.0)

    assert calls[E1] == 2
    assert (tmp_path / E1 / "a.dcm").read_bytes() == b"x"


async def test_download_entity_exhausts_retries_then_raises(tmp_path):
    # Permanently failing entity: raises after download_retries+1 attempts.
    calls = {E1: 0}

    def handler(request):
        calls[E1] += 1
        return httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(
                [E1],
                tmp_path,
                download_retries=2,
                retry_backoff=0.0,
            )

    assert calls[E1] == 3  # 1 initial + 2 retries
    assert exc_info.value.response.status_code == 503


async def test_download_entity_negative_retries_means_single_attempt(tmp_path):
    calls = {E1: 0}

    def handler(request):
        calls[E1] += 1
        return httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E1], tmp_path, download_retries=-1)

    assert calls[E1] == 1


async def test_download_entity_does_not_retry_4xx(tmp_path):
    # A 404 is not transient — fail fast, no retries.
    calls = {E1: 0}

    def handler(request):
        calls[E1] += 1
        return httpx.Response(404)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(
                [E1],
                tmp_path,
                download_retries=3,
                retry_backoff=0.0,
            )

    assert calls[E1] == 1
    assert exc_info.value.response.status_code == 404


async def test_download_entity_4xx_error_names_entity_and_server_detail(tmp_path):
    calls = {"n": 0}

    class _Detail(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"detail": "No instances visible in series se-1"}'

    def handler(request):
        calls["n"] += 1
        return httpx.Response(404, stream=_Detail())

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E7], tmp_path, retry_backoff=0.0)

    assert calls["n"] == 1
    assert exc_info.value.response.status_code == 404
    assert E7 in str(exc_info.value)
    assert "No instances visible in series se-1" in str(exc_info.value)


async def test_download_entity_dropped_stream_names_entity_after_retries(tmp_path):
    calls = {"n": 0}

    class _Truncated(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"\x00" * 512
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, stream=_Truncated())

    with pytest.raises(RuntimeError, match=f"entity {E7} failed after 2 attempts") as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E7], tmp_path, download_retries=1, retry_backoff=0.0)

    assert calls["n"] == 2
    assert isinstance(exc_info.value.__cause__, httpx.TransportError)


async def test_download_entity_mid_body_drop_leaves_existing_files_untouched(tmp_path):
    # The realistic failure: the body starts streaming, then the peer goes away.
    calls = {E1: 0}
    good = _make_tar({f"{E1}/a.dcm": b"x"})

    class _Truncated(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield good[:512]
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    def handler(request):
        calls[E1] += 1
        if calls[E1] == 1:
            return httpx.Response(200, stream=_Truncated())
        return httpx.Response(200, content=good)

    (tmp_path / E1).mkdir()
    (tmp_path / E1 / "keep").write_bytes(b"old")
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([E1], tmp_path, retry_backoff=0.0)

    assert calls[E1] == 2
    assert (tmp_path / E1 / "a.dcm").read_bytes() == b"x"
    assert (tmp_path / E1 / "keep").read_bytes() == b"old"


async def test_download_retry_is_isolated_per_entity(tmp_path):
    # e1 fails once then succeeds; e2 succeeds first try — retries don't leak.
    calls = {E1: 0, E2: 0}

    def handler(request):
        eid = json.loads(request.content)["entity_ids"][0]
        calls[eid] += 1
        if eid == E1 and calls[eid] == 1:
            raise httpx.RemoteProtocolError("boom", request=request)
        return httpx.Response(200, content=_make_tar({f"{eid}/f": b"x"}))

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([E1, E2], tmp_path, retry_backoff=0.0)

    assert calls[E1] == 2
    assert calls[E2] == 1
    assert (tmp_path / E1 / "f").read_bytes() == b"x"
    assert (tmp_path / E2 / "f").read_bytes() == b"x"


def _parts(request) -> list:
    """The (headers, content) of each multipart part, in body order."""
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    raw_parts = request.content.split(b"--" + boundary)[1:-1]
    return [tuple(part.strip(b"\r\n").split(b"\r\n\r\n", 1)) for part in raw_parts]


async def test_upload_posts_the_descriptor_before_the_files_and_returns_the_location():
    requests = []
    location = {"store": "minio", "locator": {"key": "p/e-1/", "is_prefix": True}}

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=location)

    async with StorageClient(
        base_url="http://storage-api.svc",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        out = await storage.upload("e-1", [("model.bin", b"weights"), ("sub/cfg.json", b"{}")])

    [request] = requests
    assert out == location
    assert (request.method, request.url.path) == ("POST", "/v1/entities/e-1/upload")
    assert request.headers["x-forwarded-access-token"] == "tok"
    # storage-api refuses a descriptor that comes after the files.
    parts = _parts(request)
    assert [re.search(rb'name="([^"]+)"', head).group(1) for head, _ in parts] == [b"descriptor", b"files", b"files"]
    assert json.loads(parts[0][1]) == {"store": None, "unit": "folder", "immutable": False}
    assert b'filename="sub/cfg.json"' in parts[2][0]
    assert [content for _, content in parts[1:]] == [b"weights", b"{}"]


async def test_upload_sends_store_unit_and_immutable():
    descriptors = []

    def handler(request):
        descriptors.append(json.loads(_parts(request)[0][1]))
        return httpx.Response(200, json={"store": "minio", "locator": {"key": "p/e-1/model.bin"}})

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.upload("e-1", [("model.bin", b"w")], store="minio", unit="file", immutable=True)

    assert descriptors == [{"store": "minio", "unit": "file", "immutable": True}]


async def test_register_location_posts_the_store_and_locator():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=json.loads(request.content))

    locator = {"study_uid": "1.2", "series_uid": "1.2.3"}
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        out = await storage.register_location("e-1", "dcm4chee", locator)

    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/v1/entities/e-1/locations")
    assert json.loads(request.content) == {"store": "dcm4chee", "locator": locator}
    assert out == {"store": "dcm4chee", "locator": locator}


async def test_locations_lists_the_entitys_locations():
    requests = []
    location = {"store": "dcm4chee", "locator": {"study_uid": "1.2", "series_uid": "1.2.3"}}

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[location])

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        assert await storage.locations("e-1") == [location]

    [request] = requests
    assert (request.method, request.url.path) == ("GET", "/v1/entities/e-1/locations")


async def test_a_503_that_says_when_to_come_back_is_not_resent(monkeypatch):
    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503, headers={"Retry-After": "30"}, json={"detail": "busy"})

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError) as listed:
            await storage.locations("e-1")

    assert len(calls) == 1
    assert listed.value.response.headers["retry-after"] == "30"


async def test_the_retry_budget_is_the_clients_own(monkeypatch):
    monkeypatch.setattr("data_api._http.backoff_delay", lambda attempt, factor: 0)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    async with StorageClient(base_url="http://s", retries=1, transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError):
            await storage.locations("e-1")

    assert len(calls) == 2


async def test_token_callable_and_project_reach_every_request(tmp_path):
    project = "4f1c2a9e-0000-4000-8000-000000000001"
    tokens = iter(["tok-1", "tok-2"])
    seen = []

    def handler(request):
        seen.append((request.headers.get("authorization"), request.headers.get("project")))
        if request.url.path == "/v1/download":
            return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))
        return httpx.Response(200, json=[])

    async with StorageClient(
        base_url="http://s",
        access_token=lambda: next(tokens),
        project=project,
        transport=httpx.MockTransport(handler),
    ) as storage:
        await storage.download_entities([E1], tmp_path)
        await storage.locations(E1)

    assert [token for token, _ in seen] == ["Bearer tok-1", "Bearer tok-2"]
    assert [parse_project_header(header) for _, header in seen] == [UUID(project)] * 2


async def test_on_a_shared_client_every_request_carries_the_token_project_and_timeouts_and_closing_keeps_it(tmp_path):
    project = "4f1c2a9e-0000-4000-8000-000000000001"
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/v1/download":
            return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, json={"store": "minio", "locator": {}})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared:
        async with StorageClient(
            base_url="http://s", access_token="tok", project=project, http_client=shared
        ) as storage:
            await storage.download_entities([E1], tmp_path)
            await storage.upload(E1, [("a.dcm", b"x")])
        assert not shared.is_closed
        assert (shared.auth, "project" in shared.headers) == (None, False)

    reads = httpx.Timeout(3600, connect=10.0, read=120.0).as_dict()
    assert [request.extensions["timeout"] for request in seen] == [
        reads,
        httpx.Timeout(3600, connect=10.0).as_dict(),
    ]
    assert {(request.headers["authorization"], request.headers["project"]) for request in seen} == {
        ("Bearer tok", json.dumps({"id": project}))
    }


def _make_raw_tar(members) -> bytes:
    """Tar from ``(name, content_or_None, extra TarInfo attrs)``; links and special files carry no content."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content, attrs in members:
            info = tarfile.TarInfo(name)
            for key, value in attrs.items():
                setattr(info, key, value)
            info.size = len(content or b"")
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    return buf.getvalue()


@pytest.mark.parametrize(
    "hostile",
    [
        (f"{E2}/victim.dcm", b"planted", {}),
        (f"{E1}0/x.dcm", b"planted", {}),
        (f"{E1}/../{E2}/victim.dcm", b"planted", {}),
        ("../escaped.dcm", b"planted", {}),
        ("/abs/escaped.dcm", b"planted", {}),
        (f"{E1}//x.dcm", b"x", {}),
        (f"{E1}/./x.dcm", b"x", {}),
        (f"{E1}/" + "n" * 100 + "\x00.dcm", b"x", {}),
        (E1, b"not a folder", {}),
        (f"{E1}/to-e2", None, {"type": tarfile.SYMTYPE, "linkname": f"../{E2}"}),
        (f"{E1}/inside", None, {"type": tarfile.SYMTYPE, "linkname": "ok.dcm"}),
        (f"{E1}/hard", None, {"type": tarfile.LNKTYPE, "linkname": f"{E2}/victim.dcm"}),
        (f"{E1}/fifo", None, {"type": tarfile.FIFOTYPE}),
        (f"{E1}/dev", None, {"type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}),
    ],
    ids=[
        "other-entity",
        "sibling-prefix",
        "dotdot-inside",
        "dotdot-escape",
        "absolute",
        "empty-segment",
        "dot-segment",
        "nul-in-long-name",
        "entity-as-file",
        "symlink-out",
        "symlink-in",
        "hardlink",
        "fifo",
        "device",
    ],
)
async def test_download_refuses_unsafe_member_before_writing_anything(tmp_path, hostile):
    # The archive is untrusted: one bad member refuses it whole, without a retry or a byte on disk.
    calls = {"n": 0}
    archive = _make_raw_tar([(f"{E1}/ok.dcm", b"ok", {}), hostile, (f"{E1}/hard", b"overwrite", {})])

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, content=archive)

    out = tmp_path / "out"
    (out / E2).mkdir(parents=True)
    (out / E2 / "victim.dcm").write_bytes(b"original")
    with pytest.raises(tarfile.TarError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E1], out, retry_backoff=0.0)

    assert calls["n"] == 1
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "out",
        f"out/{E2}",
        f"out/{E2}/victim.dcm",
    ]
    assert (out / E2 / "victim.dcm").read_bytes() == b"original"
    assert "Unsafe member" in str(exc_info.value)


async def test_download_confines_each_archive_to_its_own_entity(tmp_path):
    # e2 is requested in the same call, but e1's archive must still not reach e2/. One at a time, e2
    # first, so e2's own download has finished when e1's archive is refused.
    archives = {
        E1: _make_tar({f"{E1}/ok.dcm": b"ok", f"{E2}/own.dcm": b"planted"}),
        E2: _make_tar({f"{E2}/own.dcm": b"own"}),
    }

    def handler(request):
        ids = json.loads(request.content)["entity_ids"]
        return httpx.Response(200, content=archives[E1 if E1 in ids else E2])

    with pytest.raises(tarfile.TarError):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities([E2, E1], tmp_path, max_concurrency=1)

    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [E2, f"{E2}/own.dcm"]
    assert (tmp_path / E2 / "own.dcm").read_bytes() == b"own"


async def test_download_keeps_nested_paths_and_directories(tmp_path):
    entity_id = "3f1c2a9e-7b4d-4e8a-9c61-0d2b5f8e7a13"
    archive = _make_raw_tar(
        [
            (f"{entity_id}/sub", None, {"type": tarfile.DIRTYPE}),
            (f"{entity_id}/sub/deep/model.pt", b"w", {}),
            (f"{entity_id}/1.2.3..dcm", b"d", {}),
            (f"{entity_id}/with space\\back.dcm", b"s", {}),
        ]
    )
    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
    ) as storage:
        await storage.download_entities([entity_id], tmp_path)

    assert (tmp_path / entity_id / "sub" / "deep" / "model.pt").read_bytes() == b"w"
    assert (tmp_path / entity_id / "1.2.3..dcm").read_bytes() == b"d"
    assert (tmp_path / entity_id / "with space\\back.dcm").read_bytes() == b"s"


async def test_download_never_extracts_unfiltered(tmp_path, monkeypatch):
    # An interpreter without extraction filters must fail loudly, not fall back to trusting the archive.
    unfiltered = []
    extractall = tarfile.TarFile.extractall

    def extractall_without_filters(self, path=".", members=None, *, numeric_owner=False, **kwargs):
        if "filter" in kwargs:
            raise TypeError("extractall() got an unexpected keyword argument 'filter'")
        unfiltered.append(path)
        extractall(self, path, members, numeric_owner=numeric_owner, filter="fully_trusted")

    monkeypatch.setattr(tarfile.TarFile, "extractall", extractall_without_filters)
    archive = _make_tar({f"{E1}/a.dcm": b"x"})
    with pytest.raises(TypeError):
        async with StorageClient(
            base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
        ) as storage:
            await storage.download_entities([E1], tmp_path, retry_backoff=0.0)

    assert unfiltered == []


async def test_download_entities_cancels_and_cleans_up_siblings_when_one_fails(tmp_path):
    e2_started = asyncio.Event()
    e2_cancelled = asyncio.Event()

    async def handler(request):
        if json.loads(request.content)["entity_ids"][0] == E2:
            e2_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                e2_cancelled.set()
                raise
        await e2_started.wait()
        return httpx.Response(404)

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError):
            await asyncio.wait_for(storage.download_entities([E1, E2], tmp_path), 5)
        assert e2_cancelled.is_set()
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "pick, expected",
    [(min, [1.0, 2.0, 4.0, 8.0, 15.0, 15.0]), (max, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0])],
    ids=["low", "high"],
)
async def test_download_entities_default_budget_is_jittered_and_capped(tmp_path, monkeypatch, pick, expected):
    sleeps = []

    async def _sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("data_api.storage.client.asyncio.sleep", _sleep)
    monkeypatch.setattr(random, "uniform", lambda low, high: pick(low, high))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(502)

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError):
            await storage.download_entities([E1], tmp_path)

    assert len(calls) == 7
    assert sleeps == expected


async def test_download_stages_the_archive_hidden_in_the_output_dir(tmp_path):
    staged = []
    good = _make_tar({f"{E1}/a.dcm": b"x"})

    class _Recording(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield good[:512]
            staged.extend(p.name for p in tmp_path.iterdir() if p.is_file())
            yield good[512:]

    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=_Recording()))
    ) as storage:
        await storage.download_entities([E1], tmp_path)

    assert len(staged) == 1 and staged[0].startswith(".") and staged[0].endswith(".tar")
    assert sorted(p.name for p in tmp_path.iterdir()) == [E1]


async def test_download_posts_only_the_entity_ids(tmp_path):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=_make_tar({f"{E1}/a.dcm": b"x"}))

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([E1], tmp_path)

    assert bodies == [{"entity_ids": [E1]}]


async def test_download_asks_for_and_extracts_the_canonical_spelling_of_each_id(tmp_path):
    entity_id = "3f1c2a9e-7b4d-4e8a-9c61-0d2b5f8e7a13"
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        # storage-api names the members by the canonical id, whatever spelling was asked for.
        return httpx.Response(200, content=_make_tar({f"{entity_id}/a.dcm": b"x"}))

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities([entity_id.upper(), entity_id.replace("-", "")], tmp_path, max_concurrency=1)

    assert bodies == [{"entity_ids": [entity_id]}] * 2
    assert (tmp_path / entity_id / "a.dcm").read_bytes() == b"x"


async def test_download_counts_files_in_this_archive_not_files_already_on_disk(tmp_path):
    (tmp_path / E1).mkdir()
    (tmp_path / E1 / "from-an-earlier-run.dcm").write_bytes(b"old")
    with pytest.raises(RuntimeError, match="Incomplete download"):
        async with StorageClient(
            base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=_make_tar({})))
        ) as storage:
            await storage.download_entities([E1], tmp_path, retry_backoff=0.0)


async def test_download_names_each_entity_whose_archive_part_holds_no_file(tmp_path):
    archive = _make_raw_tar([(f"{E1}/a.dcm", b"x", {}), (f"{E2}/sub", None, {"type": tarfile.DIRTYPE})])
    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
    ) as storage:
        with pytest.raises(RuntimeError, match=rf"Incomplete download.*\['{E2}'\]"):
            await storage.download([E1, E2], tmp_path)


async def test_upload_waits_for_the_store_write_beyond_the_read_timeout():
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={"store": "minio", "locator": {"key": "p/e-1/", "is_prefix": True}})

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.upload("e-1", [("model.bin", b"w")])

    assert timeouts[0]["read"] == 3600
    assert timeouts[0]["connect"] == 10.0
