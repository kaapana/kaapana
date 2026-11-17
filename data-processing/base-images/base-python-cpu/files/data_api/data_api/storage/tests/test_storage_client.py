"""Unit tests for StorageClient — async, no network (httpx.MockTransport).

A fake DataClient resolves coordinates and a MockTransport streams a small
in-memory tar, exercising the download orchestration + completeness check.
"""

import asyncio
import io
import json
import random
import tarfile
from pathlib import Path

import httpx
import pytest
from data_api import StorageClient


class _FakeData:
    """Minimal stand-in for DataClient (awaitable get_entity + static coords)."""

    def __init__(self, coords_by_id):
        self._coords = coords_by_id

    async def get_entity(self, entity_id):
        return {"id": entity_id, "storage_coordinates": self._coords[entity_id]}

    @staticmethod
    def get_storage_coordinates(entity):
        return entity["storage_coordinates"]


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
    # tar scoped to that entity. We verify each request carries a single item and
    # the union materialises under <entity_id>/.
    seen = []
    files_per_id = {"e1": ("e1/a.dcm", b"x"), "e2": ("e2/model.bin", b"y")}

    def handler(request):
        body = json.loads(request.content)
        assert len(body["items"]) == 1  # one entity per request
        item = body["items"][0]
        seen.append(item["id"])
        assert str(request.url).endswith("/v1/download")
        assert request.headers.get("x-forwarded-access-token") == "tok"
        name, content = files_per_id[item["id"]]
        return httpx.Response(200, content=_make_tar({name: content}))

    data = _FakeData(
        {
            "e1": [{"type": "pacs", "pacs_id": "p", "study_uid": "s", "series_uid": "se"}],
            "e2": [{"type": "s3", "bucket": "b", "key": "k"}],
        }
    )
    async with StorageClient(
        base_url="http://storage-api.svc",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        await storage.download_entities(["e1", "e2"], tmp_path, data_client=data)

    assert (tmp_path / "e1" / "a.dcm").read_bytes() == b"x"
    assert (tmp_path / "e2" / "model.bin").read_bytes() == b"y"
    assert set(seen) == {"e1", "e2"}


async def test_download_entities_bounds_concurrency(tmp_path, monkeypatch):
    # The semaphore must cap simultaneous downloads at max_concurrency while still
    # actually running them in parallel.
    ids = [f"e{i}" for i in range(20)]
    data = _FakeData({eid: [{"type": "s3", "bucket": "b", "key": eid}] for eid in ids})

    inflight = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_download(items, output):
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
        await storage.download_entities(ids, tmp_path, data_client=data, max_concurrency=5)

    assert peak <= 5
    assert peak > 1  # proves the downloads actually overlapped


async def test_download_entities_fails_loud_on_incomplete(tmp_path):
    # e2's request yields an empty archive -> completeness check must raise.
    def handler(request):
        item = json.loads(request.content)["items"][0]
        if item["id"] == "e1":
            return httpx.Response(200, content=_make_tar({"e1/a.dcm": b"x"}))
        return httpx.Response(200, content=_make_tar({}))

    data = _FakeData(
        {
            "e1": [{"type": "s3", "bucket": "b", "key": "k"}],
            "e2": [{"type": "s3", "bucket": "b", "key": "k2"}],
        }
    )
    with pytest.raises(RuntimeError, match="Incomplete download"):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(["e1", "e2"], tmp_path, data_client=data)


async def test_download_entities_noop_on_empty(tmp_path):
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("storage-api should not be contacted for empty input")

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        out = await storage.download_entities([], tmp_path, data_client=_FakeData({}))
    assert out == tmp_path


async def test_download_entity_retries_on_transport_error(tmp_path):
    # A storage-api restart mid-stream must be retried, not fail the entity.
    calls = {"e1": 0}

    def handler(request):
        eid = json.loads(request.content)["items"][0]["id"]
        calls[eid] += 1
        if calls[eid] == 1:
            raise httpx.RemoteProtocolError("peer closed connection", request=request)
        return httpx.Response(200, content=_make_tar({"e1/a.dcm": b"x"}))

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(
        base_url="http://s",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["e1"] == 2
    assert (tmp_path / "e1" / "a.dcm").read_bytes() == b"x"


async def test_download_entity_retries_on_read_timeout(tmp_path):
    # A peer that stops sending mid-body surfaces as ReadTimeout, a TransportError.
    calls = {"e1": 0}

    def handler(request):
        calls["e1"] += 1
        if calls["e1"] == 1:
            raise httpx.ReadTimeout("no bytes for read_timeout seconds", request=request)
        return httpx.Response(200, content=_make_tar({"e1/a.dcm": b"x"}))

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["e1"] == 2


def test_storage_client_bounds_connect_and_read_timeouts():
    storage = StorageClient(base_url="http://s")
    t = storage._client.timeout
    assert (t.connect, t.read, t.write) == (10.0, 120.0, 3600)


async def test_download_entity_retries_on_retryable_status(tmp_path):
    # A 503 (in _RETRY_STATUS) is retried.
    calls = {"e1": 0}

    def handler(request):
        eid = json.loads(request.content)["items"][0]["id"]
        calls[eid] += 1
        if calls[eid] == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=_make_tar({"e1/a.dcm": b"x"}))

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["e1"] == 2
    assert (tmp_path / "e1" / "a.dcm").read_bytes() == b"x"


async def test_download_entity_exhausts_retries_then_raises(tmp_path):
    # Permanently failing entity: raises after download_retries+1 attempts.
    calls = {"e1": 0}

    def handler(request):
        calls["e1"] += 1
        return httpx.Response(503)

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(
                ["e1"],
                tmp_path,
                data_client=data,
                download_retries=2,
                retry_backoff=0.0,
            )

    assert calls["e1"] == 3  # 1 initial + 2 retries
    assert exc_info.value.response.status_code == 503


async def test_download_entity_negative_retries_means_single_attempt(tmp_path):
    calls = {"e1": 0}

    def handler(request):
        calls["e1"] += 1
        return httpx.Response(503)

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(httpx.HTTPStatusError):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(["e1"], tmp_path, data_client=data, download_retries=-1)

    assert calls["e1"] == 1


async def test_download_entity_does_not_retry_4xx(tmp_path):
    # A 404 is not transient — fail fast, no retries.
    calls = {"e1": 0}

    def handler(request):
        calls["e1"] += 1
        return httpx.Response(404)

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(
                ["e1"],
                tmp_path,
                data_client=data,
                download_retries=3,
                retry_backoff=0.0,
            )

    assert calls["e1"] == 1
    assert exc_info.value.response.status_code == 404


async def test_download_entity_4xx_error_names_entity_and_server_detail(tmp_path):
    calls = {"n": 0}

    class _Detail(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"detail": "No instances visible in series se-1"}'

    def handler(request):
        calls["n"] += 1
        return httpx.Response(404, stream=_Detail())

    data = _FakeData({"entity-7": [{"type": "pacs", "pacs_id": "p", "study_uid": "s", "series_uid": "se-1"}]})
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(["entity-7"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["n"] == 1
    assert exc_info.value.response.status_code == 404
    assert "entity-7" in str(exc_info.value)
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

    data = _FakeData({"entity-7": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(RuntimeError, match="entity entity-7 failed after 2 attempts") as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(
                ["entity-7"], tmp_path, data_client=data, download_retries=1, retry_backoff=0.0
            )

    assert calls["n"] == 2
    assert isinstance(exc_info.value.__cause__, httpx.TransportError)


async def test_download_entity_mid_body_drop_leaves_existing_files_untouched(tmp_path):
    # The realistic failure: the body starts streaming, then the peer goes away.
    calls = {"e1": 0}
    good = _make_tar({"e1/a.dcm": b"x"})

    class _Truncated(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield good[:512]
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    def handler(request):
        calls["e1"] += 1
        if calls["e1"] == 1:
            return httpx.Response(200, stream=_Truncated())
        return httpx.Response(200, content=good)

    (tmp_path / "e1").mkdir()
    (tmp_path / "e1" / "keep").write_bytes(b"old")
    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["e1"] == 2
    assert (tmp_path / "e1" / "a.dcm").read_bytes() == b"x"
    assert (tmp_path / "e1" / "keep").read_bytes() == b"old"


async def test_download_retry_is_isolated_per_entity(tmp_path):
    # e1 fails once then succeeds; e2 succeeds first try — retries don't leak.
    calls = {"e1": 0, "e2": 0}

    def handler(request):
        eid = json.loads(request.content)["items"][0]["id"]
        calls[eid] += 1
        if eid == "e1" and calls[eid] == 1:
            raise httpx.RemoteProtocolError("boom", request=request)
        return httpx.Response(200, content=_make_tar({f"{eid}/f": b"x"}))

    data = _FakeData(
        {
            "e1": [{"type": "s3", "bucket": "b", "key": "k1"}],
            "e2": [{"type": "s3", "bucket": "b", "key": "k2"}],
        }
    )
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities(["e1", "e2"], tmp_path, data_client=data, retry_backoff=0.0)

    assert calls["e1"] == 2
    assert calls["e2"] == 1
    assert (tmp_path / "e1" / "f").read_bytes() == b"x"
    assert (tmp_path / "e2" / "f").read_bytes() == b"x"


async def test_upload_posts_multipart_and_returns_coordinates():
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["token"] = request.headers.get("x-forwarded-access-token")
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={"coordinates": [{"type": "s3", "bucket": "proj", "key": "models/run-1/model.bin"}]},
        )

    async with StorageClient(
        base_url="http://storage-api.svc",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    ) as storage:
        coords = await storage.upload(
            files=[("model.bin", b"weights")],
            store="s3",
            target={"bucket": "proj", "key_prefix": "models/run-1/"},
        )

    assert coords == [{"type": "s3", "bucket": "proj", "key": "models/run-1/model.bin"}]
    assert captured["url"].endswith("/v1/upload")
    assert captured["token"] == "tok"
    assert captured["content_type"].startswith("multipart/form-data")
    # Descriptor JSON merges the store discriminator with the target hints.
    assert b'"store": "s3"' in captured["body"]
    assert b'"bucket": "proj"' in captured["body"]
    assert b"weights" in captured["body"]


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
        ("e2/victim.dcm", b"planted", {}),
        ("e10/x.dcm", b"planted", {}),
        ("e1/../e2/victim.dcm", b"planted", {}),
        ("../escaped.dcm", b"planted", {}),
        ("/abs/escaped.dcm", b"planted", {}),
        ("e1//x.dcm", b"x", {}),
        ("e1/./x.dcm", b"x", {}),
        ("e1/" + "n" * 100 + "\x00.dcm", b"x", {}),
        ("e1", b"not a folder", {}),
        ("e1/to-e2", None, {"type": tarfile.SYMTYPE, "linkname": "../e2"}),
        ("e1/inside", None, {"type": tarfile.SYMTYPE, "linkname": "ok.dcm"}),
        ("e1/hard", None, {"type": tarfile.LNKTYPE, "linkname": "e2/victim.dcm"}),
        ("e1/fifo", None, {"type": tarfile.FIFOTYPE}),
        ("e1/dev", None, {"type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}),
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
    archive = _make_raw_tar([("e1/ok.dcm", b"ok", {}), hostile, ("e1/hard", b"overwrite", {})])

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, content=archive)

    out = tmp_path / "out"
    (out / "e2").mkdir(parents=True)
    (out / "e2" / "victim.dcm").write_bytes(b"original")
    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(tarfile.TarError) as exc_info:
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(["e1"], out, data_client=data, retry_backoff=0.0)

    assert calls["n"] == 1
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "out",
        "out/e2",
        "out/e2/victim.dcm",
    ]
    assert (out / "e2" / "victim.dcm").read_bytes() == b"original"
    assert "Unsafe member" in str(exc_info.value)


async def test_download_confines_each_archive_to_its_own_entity(tmp_path):
    # e2 is requested in the same call, but e1's archive must still not reach e2/. One at a time, e2
    # first, so e2's own download has finished when e1's archive is refused.
    archives = {
        "e1": _make_tar({"e1/ok.dcm": b"ok", "e2/own.dcm": b"planted"}),
        "e2": _make_tar({"e2/own.dcm": b"own"}),
    }

    def handler(request):
        ids = [item["id"] for item in json.loads(request.content)["items"]]
        return httpx.Response(200, content=archives["e1" if "e1" in ids else "e2"])

    data = _FakeData({eid: [{"type": "s3", "bucket": "b", "key": eid}] for eid in archives})
    with pytest.raises(tarfile.TarError):
        async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
            await storage.download_entities(["e2", "e1"], tmp_path, data_client=data, max_concurrency=1)

    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["e2", "e2/own.dcm"]
    assert (tmp_path / "e2" / "own.dcm").read_bytes() == b"own"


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
    data = _FakeData({entity_id: [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
    ) as storage:
        await storage.download_entities([entity_id], tmp_path, data_client=data)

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
    archive = _make_tar({"e1/a.dcm": b"x"})
    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(TypeError):
        async with StorageClient(
            base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
        ) as storage:
            await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)

    assert unfiltered == []


async def test_download_entities_cancels_and_cleans_up_siblings_when_one_fails(tmp_path):
    e2_started = asyncio.Event()
    e2_cancelled = asyncio.Event()

    async def handler(request):
        if json.loads(request.content)["items"][0]["id"] == "e2":
            e2_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                e2_cancelled.set()
                raise
        await e2_started.wait()
        return httpx.Response(404)

    data = _FakeData({eid: [{"type": "s3", "bucket": "b", "key": eid}] for eid in ("e1", "e2")})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError):
            await asyncio.wait_for(storage.download_entities(["e1", "e2"], tmp_path, data_client=data), 5)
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

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        with pytest.raises(httpx.HTTPStatusError):
            await storage.download_entities(["e1"], tmp_path, data_client=data)

    assert len(calls) == 7
    assert sleeps == expected


async def test_download_stages_the_archive_hidden_in_the_output_dir(tmp_path):
    staged = []
    good = _make_tar({"e1/a.dcm": b"x"})

    class _Recording(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield good[:512]
            staged.extend(p.name for p in tmp_path.iterdir() if p.is_file())
            yield good[512:]

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=_Recording()))
    ) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data)

    assert len(staged) == 1 and staged[0].startswith(".") and staged[0].endswith(".tar")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["e1"]


async def test_download_does_not_send_a_format(tmp_path):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=_make_tar({"e1/a.dcm": b"x"}))

    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.download_entities(["e1"], tmp_path, data_client=data)

    assert bodies == [{"items": [{"id": "e1", "coordinates": [{"type": "s3", "bucket": "b", "key": "k"}]}]}]


async def test_download_counts_files_in_this_archive_not_files_already_on_disk(tmp_path):
    (tmp_path / "e1").mkdir()
    (tmp_path / "e1" / "from-an-earlier-run.dcm").write_bytes(b"old")
    data = _FakeData({"e1": [{"type": "s3", "bucket": "b", "key": "k"}]})
    with pytest.raises(RuntimeError, match="Incomplete download"):
        async with StorageClient(
            base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=_make_tar({})))
        ) as storage:
            await storage.download_entities(["e1"], tmp_path, data_client=data, retry_backoff=0.0)


async def test_download_names_each_item_whose_archive_part_holds_no_file(tmp_path):
    archive = _make_raw_tar([("e1/a.dcm", b"x", {}), ("e2/sub", None, {"type": tarfile.DIRTYPE})])
    items = [{"id": eid, "coordinates": [{"type": "s3", "bucket": "b", "key": eid}]} for eid in ("e1", "e2")]
    async with StorageClient(
        base_url="http://s", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=archive))
    ) as storage:
        with pytest.raises(RuntimeError, match=r"Incomplete download.*\['e2'\]"):
            await storage.download(items, tmp_path)


async def test_upload_waits_for_the_store_write_beyond_the_read_timeout():
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={"coordinates": []})

    async with StorageClient(base_url="http://s", transport=httpx.MockTransport(handler)) as storage:
        await storage.upload(files=[("model.bin", b"w")], store="s3", target={"bucket": "b", "key_prefix": "p/"})

    assert timeouts[0]["read"] == 3600
    assert timeouts[0]["connect"] == 10.0
