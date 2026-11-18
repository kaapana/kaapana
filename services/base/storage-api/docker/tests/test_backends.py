"""Tests for the highest-bug-density parse paths in the store backends.

These exercise the WADO multipart parse (PACS) and the STS XML credential parse
(S3) against canned responses. They require the heavy store deps, so they are
skipped automatically in the bare venv and run in the container/CI image.
"""

import functools
import hashlib
import io
import logging
import socket
import threading
import time
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from app.config import Settings


@contextmanager
def _sts_server(status: int, body: str, delay: float = 0):
    """Answer every POST with ``status``/``body`` after ``delay`` s; yield the endpoint and the requests as sent."""
    seen: list = []
    payload = body.encode()
    released = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "body": self.rfile.read(length).decode(),
                }
            )
            released.wait(delay)
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.handle_error = lambda request, address: None  # a late answer to a client that gave up
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"127.0.0.1:{server.server_port}", seen
    finally:
        released.set()
        server.shutdown()
        server.server_close()


@pytest.fixture
def no_proxy(monkeypatch):
    """Keep requests from routing the loopback STS fakes through a proxy taken from the environment."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.mark.usefixtures("no_proxy")
def test_sts_rejection_is_401_and_token_stays_out_of_url_and_error() -> None:
    pytest.importorskip("boto3")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    token = "secret.jwt&DurationSeconds=900"  # an "&" must not inject STS parameters
    with _sts_server(400, "<ErrorResponse/>") as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            s3._s3_client(token, f"http://{endpoint}")

    assert excinfo.value.status_code == 401
    assert "secret" not in "".join(traceback.format_exception(excinfo.value))
    [request] = seen
    assert request["path"] == "/"
    assert request["content_type"] == "application/x-www-form-urlencoded"
    form = parse_qs(request["body"])
    assert form["WebIdentityToken"] == [token]
    assert "DurationSeconds" not in form


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize(
    "status, body",
    [
        (500, "<ErrorResponse/>"),
        (200, "<html>not xml"),
        (200, '<R xmlns="https://sts.amazonaws.com/doc/2011-06-15/"/>'),
        (200, '<R xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><Credentials/></R>'),
    ],
    ids=["sts-5xx", "not-xml", "no-credentials", "missing-field"],
)
def test_sts_failure_or_unusable_answer_is_502(status, body) -> None:
    pytest.importorskip("boto3")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with _sts_server(status, body) as (endpoint, _):
        with pytest.raises(StorageError) as excinfo:
            s3._s3_client("tok", f"http://{endpoint}")
    assert excinfo.value.status_code == 502


@pytest.mark.usefixtures("no_proxy")
def test_sts_unreachable_is_502_without_token_in_error() -> None:
    pytest.importorskip("boto3")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        endpoint = f"127.0.0.1:{sock.getsockname()[1]}"
    token = "secret.jwt"
    with pytest.raises(StorageError) as excinfo:
        s3._s3_client(token, f"http://{endpoint}")

    assert excinfo.value.status_code == 502
    assert "secret" not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.usefixtures("no_proxy")
def test_s3_sts_xml_parse_and_client_wiring(monkeypatch) -> None:
    pytest.importorskip("boto3")
    pytest.importorskip("requests")
    from app.services.backends import s3

    xml = (
        '<?xml version="1.0"?>'
        "<AssumeRoleWithWebIdentityResponse "
        'xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
        "<AssumeRoleWithWebIdentityResult><Credentials>"
        "<AccessKeyId>AK</AccessKeyId>"
        "<SecretAccessKey>SK</SecretAccessKey>"
        "<SessionToken>ST</SessionToken>"
        "<Expiration>2030-01-01T00:00:00Z</Expiration>"
        "</Credentials></AssumeRoleWithWebIdentityResult>"
        "</AssumeRoleWithWebIdentityResponse>"
    )

    from unittest import mock

    client_args: dict = {}
    client = mock.MagicMock()
    monkeypatch.setattr("boto3.session.Session.client", lambda self, *a, **kw: client_args.update(kw) or client)
    settings = Settings(s3_region="eu-test-1", s3_connect_timeout=7, s3_read_timeout=11, s3_max_attempts=5)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)

    with _sts_server(200, xml) as (endpoint, seen):
        s3._s3_client("web-token", f"http://{endpoint}")

    [request] = seen
    assert "web-token" not in request["path"]
    assert parse_qs(request["body"])["WebIdentityToken"] == ["web-token"]
    assert client_args["endpoint_url"] == f"http://{endpoint}"
    assert client_args["region_name"] == "eu-test-1"
    assert client_args["aws_access_key_id"] == "AK"
    assert client_args["aws_secret_access_key"] == "SK"
    assert client_args["aws_session_token"] == "ST"
    config = client_args["config"]
    assert (config.connect_timeout, config.read_timeout) == (7, 11)
    assert config.retries == {"mode": "standard", "total_max_attempts": 5}
    assert (config.s3, config.signature_version) == ({"addressing_style": "path"}, "s3v4")
    assert config.request_checksum_calculation == config.response_checksum_validation == "when_required"
    assert client.meta.events.register_last.call_args.args[0] == "before-sign.s3"


def test_store_timeouts_and_attempts_come_from_the_environment(monkeypatch) -> None:
    assert (Settings().s3_connect_timeout, Settings().s3_read_timeout, Settings().s3_max_attempts) == (10, 60, 4)
    monkeypatch.setenv("S3_CONNECT_TIMEOUT", "30")
    monkeypatch.setenv("S3_READ_TIMEOUT", "300")
    monkeypatch.setenv("S3_MAX_ATTEMPTS", "6")
    assert (Settings().s3_connect_timeout, Settings().s3_read_timeout, Settings().s3_max_attempts) == (30, 300, 6)


@pytest.mark.usefixtures("no_proxy")
def test_sts_that_does_not_answer_in_the_read_timeout_is_502(monkeypatch) -> None:
    pytest.importorskip("boto3")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    settings = Settings(s3_connect_timeout=2, s3_read_timeout=0.3)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    with _sts_server(200, "<late/>", delay=2) as (endpoint, _):
        started = time.monotonic()
        with pytest.raises(StorageError) as excinfo:
            s3._s3_client("tok", f"http://{endpoint}")

    assert (excinfo.value.status_code, excinfo.value.detail) == (502, "Object store STS unreachable")
    assert time.monotonic() - started < 1.5


class _FakeSession:
    """Stand-in for ``requests.Session`` routing ``get`` to a test handler."""

    def __init__(self, get):
        self.get = get

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_pacs_fetch_yields_one_named_file_per_instance(monkeypatch) -> None:
    pydicom = pytest.importorskip("pydicom")
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from requests.structures import CaseInsensitiveDict

    # Build one minimal, valid DICOM instance.
    ds = pydicom.dataset.Dataset()
    ds.SOPInstanceUID = "1.2.3.4"
    ds.PatientID = "X"
    file_meta = pydicom.dataset.FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = pydicom.uid.SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = "1.2.3.4"
    file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    fds = pydicom.dataset.FileDataset("x.dcm", ds, file_meta=file_meta, preamble=b"\x00" * 128)
    buf = io.BytesIO()
    fds.save_as(buf, write_like_original=False)
    dicom_bytes = buf.getvalue()

    boundary = "BOUNDARY"
    body = (
        f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode()
        + dicom_bytes
        + f"\r\n--{boundary}--\r\n".encode()
    )

    class _QidoResp:
        def __init__(self, instances):
            self._instances = instances
            self.status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return self._instances

    class _InstanceResp:
        headers = CaseInsensitiveDict({"Content-Type": f"multipart/related; boundary={boundary}"})
        content = body

        def raise_for_status(self):
            pass

    def _fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/instances"):
            offset = int((params or {}).get("offset", 0))
            page = [{"00080018": {"Value": ["1.2.3.4"]}}] if offset == 0 else []
            return _QidoResp(page)
        return _InstanceResp()

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    out = [(n, sz, b"".join(ch)) for n, sz, ch in pacs.PacsBackend().fetch(coord, "tok")]

    assert out == [("1.2.3.4.dcm", len(dicom_bytes), dicom_bytes)]


def test_pacs_fetch_pages_qido_beyond_server_cap(monkeypatch) -> None:
    """A server that caps each QIDO page below the requested limit must not
    truncate the series — paging by actual returned count fetches them all."""
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from requests.structures import CaseInsensitiveDict

    all_uids = [f"1.2.{i}" for i in range(5)]

    def _multipart(content: bytes) -> bytes:
        return b"--B\r\nContent-Type: application/dicom\r\n\r\n" + content + b"\r\n--B--\r\n"

    class _Qido:
        def __init__(self, page):
            self._page = page
            self.status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080018": {"Value": [u]}} for u in self._page]

    class _Inst:
        def __init__(self, sop):
            self.headers = CaseInsensitiveDict({"Content-Type": "multipart/related; boundary=B"})
            self.content = _multipart(f"dcm-{sop}".encode())

        def raise_for_status(self):
            pass

    def _fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/instances"):
            offset = int((params or {}).get("offset", 0))
            return _Qido(all_uids[offset : offset + 2])  # server caps at 2 / page
        return _Inst(url.rsplit("/", 1)[-1])

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    out = [(n, sz, b"".join(ch)) for n, sz, ch in pacs.PacsBackend().fetch(coord, "tok")]

    assert [n for n, _, _ in out] == [f"{u}.dcm" for u in all_uids]
    assert out[0] == ("1.2.0.dcm", len(b"dcm-1.2.0"), b"dcm-1.2.0")


def test_pacs_fetch_raises_on_missing_sop_uid(monkeypatch) -> None:
    """A QIDO entry without a SOPInstanceUID is a loud failure, not a silent skip."""
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    class _Qido:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080016": {"Value": ["x"]}}]  # SOPClassUID, no 00080018

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(lambda *a, **k: _Qido()))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, "tok"))
    assert excinfo.value.status_code == 502
    assert excinfo.value.detail == "QIDO listing has an entry without a SOPInstanceUID"


def test_pacs_fetch_raises_when_series_lists_no_instances(monkeypatch) -> None:
    """The dicom-web-filter answers 204 for a series outside the project: never a success."""
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    class _NoContent:
        status_code = 204

        def raise_for_status(self):
            raise AssertionError("raise_for_status must not be called on 204")

        def json(self):
            raise AssertionError("204 has no body")

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(lambda *a, **k: _NoContent()))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, "tok"))
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "No instances visible in series se"


@pytest.mark.parametrize("outcome, expected", [(403, 403), (503, 502), ("unreachable", 502)])
def test_pacs_fetch_maps_filter_rejection_to_its_status(monkeypatch, outcome, expected) -> None:
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    def _get(url, **kwargs):
        if outcome == "unreachable":
            raise requests.ConnectionError("Connection refused")
        response = requests.Response()
        response.status_code = outcome
        response.url = url
        return response

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_get))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, "tok"))
    assert excinfo.value.status_code == expected


@pytest.mark.parametrize(
    "qido, wado, detail",
    [
        (("text/html", b"<html>"), None, "DICOMweb endpoint answered with invalid JSON"),
        (None, ("text/html", b"<html>"), "WADO-RS response is not a DICOM multipart"),
        (
            None,
            ("multipart/related; boundary=B", b"--B\r\nno-headers\r\n--B--"),
            "WADO-RS response is not a DICOM multipart",
        ),
        (None, ("multipart/related; boundary=B", b""), "WADO-RS response is not a DICOM multipart"),
    ],
    ids=["qido-not-json", "wado-not-multipart", "wado-part-without-headers", "wado-no-parts"],
)
def test_pacs_fetch_maps_unusable_answer_to_502(monkeypatch, qido, wado, detail) -> None:
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    def _get(url, params=None, **kwargs):
        if url.endswith("/instances"):
            first_page = b'[{"00080018": {"Value": ["1.2.3"]}}]' if not (params or {}).get("offset") else b"[]"
            content_type, content = qido or ("application/dicom+json", first_page)
        else:
            content_type, content = wado
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response.headers["Content-Type"] = content_type
        response._content = content
        return response

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_get))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, "tok"))
    assert (excinfo.value.status_code, excinfo.value.detail) == (502, detail)


@pytest.mark.parametrize("pacs_id", ["not-a-url", "ftp://pacs", "http://"])
def test_pacs_fetch_rejects_invalid_endpoint_url_with_400(pacs_id) -> None:
    pytest.importorskip("requests")
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    coord = PacsCoordinate(pacs_id=pacs_id, study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, "tok"))
    assert (excinfo.value.status_code, excinfo.value.detail) == (400, "Invalid DICOMweb endpoint URL")


def test_pacs_fetch_stops_when_server_ignores_offset(monkeypatch) -> None:
    """A server that returns the same page for every offset must not loop forever."""
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from requests.structures import CaseInsensitiveDict

    qido_calls = {"n": 0}

    class _Qido:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080018": {"Value": [u]}} for u in ("1.2.0", "1.2.1")]

    class _Inst:
        headers = CaseInsensitiveDict({"Content-Type": "multipart/related; boundary=B"})
        content = b"--B\r\nContent-Type: application/dicom\r\n\r\nd\r\n--B--\r\n"

        def raise_for_status(self):
            pass

    def _fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/instances"):
            qido_calls["n"] += 1
            return _Qido()
        return _Inst()

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    names = [n for n, _, _ in pacs.PacsBackend().fetch(coord, "tok")]

    assert names == ["1.2.0.dcm", "1.2.1.dcm"]
    assert qido_calls["n"] == 2  # first page adds two, the repeat adds none


def test_pacs_fetch_requires_access_token_and_sends_nothing(monkeypatch) -> None:
    pytest.importorskip("requests")
    import requests
    from app.models import PacsCoordinate
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    sent: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(lambda *args, **kwargs: sent.append(args)))

    coord = PacsCoordinate(pacs_id="http://pacs", study_uid="s", series_uid="se")
    with pytest.raises(StorageError) as excinfo:
        list(pacs.PacsBackend().fetch(coord, None))
    assert excinfo.value.status_code == 401
    assert sent == []


def _uploads(*files):
    """``(name, content)`` pairs as the ``(name, reader)`` files the upload endpoint hands to ``store``."""
    return [(name, io.BytesIO(content)) for name, content in files]


@functools.lru_cache
def _s3_model():
    from botocore.session import get_session

    return get_session().get_service_model("s3")


def _checked(operation: str, **params) -> None:
    """Validate a fake's call against botocore's S3 model, as the real client does before sending."""
    from botocore.validate import validate_parameters

    validate_parameters(params, _s3_model().operation_model(operation).input_shape)


class _FakeS3:
    """Minimal in-memory stand-in for a botocore S3 client: put/list/get of objects by key."""

    def __init__(self):
        self.objects: dict = {}
        self.closed: list = []
        self.uploads: dict = {}
        self.calls: list = []

    def _etag(self, key):
        return f'"{hashlib.md5(self.objects[key]).hexdigest()}"'

    def put_object(self, **params):
        _checked("PutObject", **params)
        self.calls.append(("PutObject", params["Key"]))
        self.objects[params["Key"]] = params["Body"]
        return {"ETag": self._etag(params["Key"])}

    def create_multipart_upload(self, **params):
        _checked("CreateMultipartUpload", **params)
        upload_id = f"u{len(self.uploads)}"
        self.uploads[upload_id] = {}
        self.calls.append(("CreateMultipartUpload", params["Key"]))
        return {"UploadId": upload_id}

    def upload_part(self, **params):
        _checked("UploadPart", **params)
        self.uploads[params["UploadId"]][params["PartNumber"]] = params["Body"]
        return {"ETag": f'"e{params["PartNumber"]}"'}

    def complete_multipart_upload(self, **params):
        _checked("CompleteMultipartUpload", **params)
        parts = self.uploads.pop(params["UploadId"])
        listed = params["MultipartUpload"]["Parts"]
        assert [p["PartNumber"] for p in listed] == sorted(parts)
        assert all(p["ETag"] == f'"e{p["PartNumber"]}"' for p in listed)
        self.calls.append(("CompleteMultipartUpload", params["Key"]))
        self.objects[params["Key"]] = b"".join(parts[n] for n in sorted(parts))
        return {"ETag": self._etag(params["Key"])}

    def abort_multipart_upload(self, **params):
        _checked("AbortMultipartUpload", **params)
        self.uploads.pop(params["UploadId"])
        self.calls.append(("AbortMultipartUpload", params["Key"]))

    def head_object(self, **params):
        _checked("HeadObject", **params)
        if params["Key"] not in self.objects:
            raise _s3_error(404, "404")
        return {"ContentLength": len(self.objects[params["Key"]]), "ETag": self._etag(params["Key"])}

    def delete_object(self, **params):
        _checked("DeleteObject", **params)
        self.calls.append(("DeleteObject", params["Key"]))
        self.objects.pop(params["Key"], None)

    def get_paginator(self, operation):
        objects = self.objects

        class _Paginator:
            def paginate(self_inner, Bucket, Prefix=""):
                keys = [k for k in sorted(objects) if k.startswith(Prefix)]
                yield {"Contents": [{"Key": k, "Size": len(objects[k])} for k in keys]}

        return _Paginator()

    def get_object(self, Bucket, Key):
        payload = self.objects[Key]
        closed = self.closed

        class _Body:
            def iter_chunks(self_inner, chunk_size):
                # Emit in (up to) two chunks to exercise multi-chunk streaming.
                if not payload:
                    return
                mid = max(1, len(payload) // 2)
                yield payload[:mid]
                if payload[mid:]:
                    yield payload[mid:]

            def close(self_inner):
                closed.append(Key)

        return {"ContentLength": len(payload), "Body": _Body()}


def test_s3_fetch_single_object_yields_basename(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3Coordinate
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {"single/report.txt": b"hello"}
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    coord = S3Coordinate(bucket="proj", key="single/report.txt")
    out = [(n, sz, b"".join(ch)) for n, sz, ch in s3.S3Backend().fetch(coord, "tok")]

    assert out == [("report.txt", 5, b"hello")]
    assert client.closed == ["single/report.txt"]  # the GET response is released once its chunks are read


def test_s3_object_chunks_closed_before_the_first_chunk_release_the_get(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {"k.bin": b"hello"}
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    [(_name, _size, chunks)] = s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="k.bin"), "tok")
    chunks.close()  # a download client that left before the first byte

    assert client.closed == ["k.bin"]


def test_s3_store_folder_preserves_structure_and_returns_one_prefix_coord(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    # Default unit == "folder"; a file in a sub-directory must keep its relpath.
    target = S3UploadTarget(bucket="proj", key_prefix="models/run-1")
    coords = s3.S3Backend().store(
        target,
        _uploads(("model.bin", b"weights"), ("weights/layer1.bin", b"L1")),
        "tok",
    )

    assert client.objects == {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
    }
    # One folder coordinate addressing the whole prefix.
    assert len(coords) == 1
    assert coords[0].bucket == "proj"
    assert coords[0].key == "models/run-1/"
    assert coords[0].is_prefix is True
    assert coords[0].type == "s3"


def test_s3_store_file_unit_returns_single_object_coord(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    target = S3UploadTarget(bucket="proj", key_prefix="single/", unit="file")
    coords = s3.S3Backend().store(target, _uploads(("report.txt", b"hello")), "tok")

    assert client.objects == {"single/report.txt": b"hello"}
    assert len(coords) == 1
    assert coords[0].key == "single/report.txt"
    assert coords[0].is_prefix is False


def test_s3_store_file_unit_rejects_multiple_files(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: _FakeS3())
    target = S3UploadTarget(bucket="proj", unit="file")
    with pytest.raises(ValueError, match="exactly one file"):
        s3.S3Backend().store(target, _uploads(("a", b"1"), ("b", b"2")), "tok")


def test_s3_store_folder_rejects_empty_prefix(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: _FakeS3())
    # A folder coordinate over an empty prefix would list the whole bucket on fetch.
    target = S3UploadTarget(bucket="proj", key_prefix="", unit="folder")
    with pytest.raises(ValueError, match="non-empty key_prefix"):
        s3.S3Backend().store(target, _uploads(("a", b"1")), "tok")


def test_s3_store_requires_access_token() -> None:
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(S3UploadTarget(bucket="b"), _uploads(("f", b"x")), None)
    assert excinfo.value.status_code == 401


def test_s3_fetch_requires_access_token() -> None:
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with pytest.raises(StorageError) as excinfo:
        list(s3.S3Backend().fetch(S3Coordinate(bucket="b", key="k"), None))
    assert excinfo.value.status_code == 401


def _s3_error(status: int, code: str):
    """Build the ``ClientError`` botocore raises for an S3 error answer."""
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": code, "Message": f"{code}."}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )


def test_s3_store_translates_access_denied_to_storage_error(monkeypatch):
    """The bug: an S3 AccessDenied used to escape store() and
    surface as a 500. It must now become a StorageError carrying the 403."""
    pytest.importorskip("boto3")

    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    class _DenyingS3:
        def put_object(self, **params):
            raise _s3_error(403, "AccessDenied")

    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: _DenyingS3())
    target = S3UploadTarget(bucket="proj", key_prefix="p/", unit="file")

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(target, _uploads(("f.bin", b"x")), "tok")
    assert excinfo.value.status_code == 403


@pytest.mark.parametrize("error", ["5xx", "unreachable", "read-timeout", "dropped-connection"])
def test_s3_store_maps_upstream_failure_to_502(monkeypatch, error):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

    # What botocore raises once its retries are spent.
    url = "http://s3:9000/proj/p/f.bin"
    raised = {
        "5xx": _s3_error(503, "SlowDown"),
        "unreachable": EndpointConnectionError(endpoint_url=url),
        "read-timeout": ReadTimeoutError(endpoint_url=url),
        "dropped-connection": ConnectionClosedError(endpoint_url=url),
    }[error]

    class _FailingS3:
        def put_object(self, **params):
            raise raised

    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: _FailingS3())
    target = S3UploadTarget(bucket="proj", key_prefix="p/", unit="file")

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(target, _uploads(("f.bin", b"x")), "tok")
    assert excinfo.value.status_code == 502


_STS_OK = (
    '<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
    "<AssumeRoleWithWebIdentityResult><Credentials><AccessKeyId>AK</AccessKeyId>"
    "<SecretAccessKey>secret-key-7f3a</SecretAccessKey><SessionToken>session-token-7f3a</SessionToken></Credentials>"
    "</AssumeRoleWithWebIdentityResult></AssumeRoleWithWebIdentityResponse>"
)


@contextmanager
def _store_server(answer):
    """STS on ``POST /``, S3 requests to ``answer(method, path, headers) -> (status, body)``; yields endpoint, requests."""
    seen: list = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            if self.command == "POST" and self.path == "/":
                status, payload = 200, _STS_OK.encode()
            else:
                seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body})
                status, payload = answer(self.command, self.path, self.headers)
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("ETag", '"0"')
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        # A host name, not an IP: for an IP botocore falls back to path-style addressing by itself.
        yield f"localhost:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


def _store_settings(monkeypatch, endpoint, **overrides):
    from app.services.backends import s3

    settings = Settings(
        **{"s3_endpoint_url": f"http://{endpoint}", "s3_connect_timeout": 2, "s3_read_timeout": 2, **overrides}
    )
    monkeypatch.setattr(s3, "get_settings", lambda: settings)


@pytest.mark.usefixtures("no_proxy")
def test_s3_requests_are_path_style_sigv4_without_sdk_checksums(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3

    with _store_server(lambda method, path, headers: (200, b"")) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        s3.S3Backend().store(
            S3UploadTarget(bucket="proj", key_prefix="p/", unit="file"), _uploads(("f.bin", b"data")), "web-token"
        )

    [put] = seen
    assert (put["method"], put["path"], put["body"]) == ("PUT", "/proj/p/f.bin", b"data")
    headers = {k.lower(): v for k, v in put["headers"].items()}
    assert headers["x-amz-security-token"] == "session-token-7f3a"
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
    assert "/us-east-1/s3/aws4_request" in headers["authorization"]
    # A stricter S3-compatible store may refuse the SDK's optional checksum headers or aws-chunked bodies.
    assert not [k for k in headers if k.startswith("x-amz-checksum") or k == "x-amz-sdk-checksum-algorithm"]
    assert "content-encoding" not in headers
    assert "web-token" not in str(put)


@pytest.mark.usefixtures("no_proxy")
def test_s3_session_token_stays_out_of_debug_logs(monkeypatch, caplog):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate, S3UploadTarget
    from app.services.backends import s3

    # Logging reconfigured after the backend was imported, as an operator debugging the store might do.
    for name in (None, "botocore", "botocore.endpoint", "botocore.auth", "urllib3"):
        caplog.set_level(logging.DEBUG, logger=name)
    with _store_server(lambda method, path, headers: (200, b"")) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        s3.S3Backend().store(
            S3UploadTarget(bucket="proj", key_prefix="p/", unit="file"), _uploads(("f.bin", b"data")), "web-token-7f3a"
        )
        list(s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="p/f.bin"), "web-token-7f3a"))

    assert seen and any(r.name.startswith("botocore") and r.levelno == logging.DEBUG for r in caplog.records)
    for secret in ("session-token-7f3a", "secret-key-7f3a", "web-token-7f3a"):
        assert secret not in caplog.text


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_answer_echoing_the_signed_request_stays_out_of_debug_logs(monkeypatch, caplog):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    def signature_does_not_match(method, path, headers):
        # An AWS-style answer echoes the access key id and the canonical request, session token included.
        canonical = f"{method}\n{path}\n\nx-amz-security-token:{headers['x-amz-security-token']}\n"
        return 403, (
            "<Error><Code>SignatureDoesNotMatch</Code><Message>The request signature does not match.</Message>"
            f"<AWSAccessKeyId>AK</AWSAccessKeyId><CanonicalRequest>{canonical}</CanonicalRequest></Error>"
        ).encode()

    for name in (None, "botocore", "botocore.parsers"):
        caplog.set_level(logging.DEBUG, logger=name)
    with _store_server(signature_does_not_match) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        with pytest.raises(StorageError) as excinfo:
            list(s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="p/f.bin"), "tok"))

    assert (excinfo.value.status_code, excinfo.value.detail) == (403, "The request signature does not match.")
    assert seen and any(r.name.startswith("botocore") and r.levelno == logging.DEBUG for r in caplog.records)
    assert "session-token-7f3a" not in caplog.text


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize("bucket, key", [("a/b", "k"), ("a b", "k"), ("", "k"), ("proj?x", "k"), ("proj", "")])
def test_s3_bucket_or_key_the_store_cannot_take_is_400_before_any_request(monkeypatch, bucket, key):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate, S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    calls = [lambda: list(s3.S3Backend().fetch(S3Coordinate(bucket=bucket, key=key), "tok"))]
    if key:  # an upload's key is never empty
        calls.append(
            lambda: s3.S3Backend().store(S3UploadTarget(bucket=bucket, key_prefix="p/"), _uploads(("f", b"x")), "tok")
        )
    with _store_server(lambda method, path, headers: (200, b"")) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        for call in calls:
            with pytest.raises(StorageError) as excinfo:
                call()
            assert excinfo.value.status_code == 400
            assert excinfo.value.detail in (
                f"invalid bucket name {bucket}",
                "Invalid length for parameter Key, value: 0, valid min length: 1",
            )

    assert seen == []


_ARN_BUCKETS = [
    "arn:aws:s3:us-east-1:123456789012:accesspoint/myap",
    "arn:aws:s3-object-lambda:us-east-1:123456789012:accesspoint/mylambda",
    "arn:aws:s3-outposts:us-east-1:123456789012:outpost/op-01234567890123456/accesspoint/myap",
]
# Plain names botocore 1.44.5 still sends to another host (S3 Express; an Outposts alias goes to AWS over https).
_REROUTED_BUCKETS = ["mybucket--usw2-az1--x-s3", "mybucket--use1-az4--xa-s3", "o" + "x" * 42 + "--op-s3"]
# A plain name its endpoint rules cannot place at all: an Outposts alias with an unknown hardware type.
_UNPLACEABLE_BUCKET = "o" + "x" * 55 + "--op-s3"


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize("bucket", [*_ARN_BUCKETS, "a/b", "a b", "", "proj?x"])
@pytest.mark.parametrize("call", ["download-by-key", "download-by-prefix", "upload"])
def test_s3_bucket_that_is_not_a_plain_name_is_400_before_the_token_exchange(monkeypatch, bucket, call):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate, S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with _sts_server(200, _STS_OK) as (endpoint, seen):
        settings = Settings(s3_endpoint_url=f"http://{endpoint}")
        monkeypatch.setattr(s3, "get_settings", lambda: settings)
        with pytest.raises(StorageError) as excinfo:
            if call == "upload":
                s3.S3Backend().store(S3UploadTarget(bucket=bucket, key_prefix="p/"), [("f", b"x")], "tok")
            else:
                coordinate = S3Coordinate(bucket=bucket, key="p/f.bin", is_prefix=call == "download-by-prefix")
                list(s3.S3Backend().fetch(coordinate, "tok"))

    assert (excinfo.value.status_code, excinfo.value.detail) == (400, f"invalid bucket name {bucket}")
    assert seen == []  # no token exchange, so no store request either


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize(
    "bucket, detail",
    [
        *((bucket, f"invalid bucket name {bucket}") for bucket in _REROUTED_BUCKETS),
        (_UNPLACEABLE_BUCKET, "invalid bucket name: "),  # refused by botocore itself, in its words
    ],
)
@pytest.mark.parametrize("call", ["download-by-key", "download-by-prefix", "upload"])
def test_s3_bucket_botocore_would_send_elsewhere_is_400_and_nothing_is_sent(monkeypatch, bucket, detail, call):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate, S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    sent: list = []
    monkeypatch.setattr("botocore.httpsession.URLLib3Session.send", lambda self, request: sent.append(request.url))
    with _sts_server(200, _STS_OK) as (endpoint, seen):
        # A host name, as the store has in the cluster: for an IP botocore keeps path style by itself.
        settings = Settings(s3_endpoint_url=f"http://{endpoint}".replace("127.0.0.1", "localhost"))
        monkeypatch.setattr(s3, "get_settings", lambda: settings)
        with pytest.raises(StorageError) as excinfo:
            if call == "upload":
                s3.S3Backend().store(S3UploadTarget(bucket=bucket, key_prefix="p/"), [("f", io.BytesIO(b"x"))], "tok")
            else:
                coordinate = S3Coordinate(bucket=bucket, key="p/f.bin", is_prefix=call == "download-by-prefix")
                list(s3.S3Backend().fetch(coordinate, "tok"))

    assert excinfo.value.status_code == 400 and excinfo.value.detail.startswith(detail)
    assert len(seen) == 1 and sent == []  # the token exchange ran; nothing went out for the bucket


def _ok(method, path, headers):
    return 200, b""


_OPERATIONS = {
    "GetObject": lambda c: c.get_object(Bucket="proj", Key="k"),
    "HeadObject": lambda c: c.head_object(Bucket="proj", Key="k"),
    "ListObjectsV2": lambda c: c.list_objects_v2(Bucket="proj", Prefix="p/"),
    "PutObject": lambda c: c.put_object(Bucket="proj", Key="k", Body=b"x"),
    "CreateMultipartUpload": lambda c: c.create_multipart_upload(Bucket="proj", Key="k"),
    "UploadPart": lambda c: c.upload_part(Bucket="proj", Key="k", UploadId="u", PartNumber=1, Body=b"x"),
    "CompleteMultipartUpload": lambda c: c.complete_multipart_upload(
        Bucket="proj", Key="k", UploadId="u", MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": '"e"'}]}
    ),
    "AbortMultipartUpload": lambda c: c.abort_multipart_upload(Bucket="proj", Key="k", UploadId="u"),
    "DeleteObject": lambda c: c.delete_object(Bucket="proj", Key="k", IfMatch='"e"'),
}


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize("moved", ["host", "port", "scheme"])
@pytest.mark.parametrize("operation", sorted(_OPERATIONS))
def test_s3_client_signs_and_sends_nothing_for_a_host_other_than_the_store(monkeypatch, moved, operation):
    pytest.importorskip("boto3")
    from urllib.parse import urlsplit

    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with _store_server(_ok) as (endpoint, seen), _store_server(_ok) as (elsewhere, seen_elsewhere):
        _store_settings(monkeypatch, endpoint, s3_max_attempts=1)
        client = s3._s3_client("tok", f"http://{endpoint}")
        origin = {
            "host": f"http://127.0.0.1:{endpoint.rsplit(':', 1)[1]}",
            "port": f"http://{elsewhere}",
            "scheme": f"https://{endpoint}",
        }[moved]

        def move(request, **kwargs):  # what an endpoint rule of a later botocore could do for some bucket name
            request.url = origin + urlsplit(request.url).path

        client.meta.events.register("before-sign.s3", move)
        with pytest.raises(StorageError) as excinfo:
            _OPERATIONS[operation](client)

    assert (excinfo.value.status_code, excinfo.value.detail) == (400, "invalid bucket name proj")
    assert seen == [] and seen_elsewhere == []


@pytest.mark.parametrize("bucket", ["proj", "project-1a2b3c4d", "Proj_Upper", "a.b-c", "x" * 63, "my--ol-s3"])
def test_s3_plain_bucket_names_pass_the_check(bucket):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    s3._check_bucket(bucket)


@pytest.mark.usefixtures("no_proxy")
def test_s3_rejection_keeps_its_status_and_message(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    denied = b"<Error><Code>AccessDenied</Code><Message>Access Denied.</Message></Error>"
    with _store_server(lambda method, path, headers: (403, denied)) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        with pytest.raises(StorageError) as excinfo:
            s3.S3Backend().store(
                S3UploadTarget(bucket="proj", key_prefix="p/", unit="file"), _uploads(("f", b"x")), "tok"
            )

    assert (excinfo.value.status_code, excinfo.value.detail) == (403, "Access Denied.")
    assert [r["method"] for r in seen] == ["PUT"]  # a 4xx is not retried


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_failure_is_retried_up_to_the_attempts_then_502(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    failed = b"<Error><Code>InternalError</Code><Message>boom</Message></Error>"
    with _store_server(lambda method, path, headers: (500, failed)) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint, s3_max_attempts=2)
        with pytest.raises(StorageError) as excinfo:
            list(s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="p/f.bin"), "tok"))

    assert excinfo.value.status_code == 502
    assert len(seen) == 2


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_that_does_not_answer_is_502_after_the_attempts(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    released = threading.Event()

    def stalled(method, path, headers):
        released.wait(3)
        return 200, b"late"

    with _store_server(stalled) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint, s3_read_timeout=0.3, s3_max_attempts=2)
        started = time.monotonic()
        with pytest.raises(StorageError) as excinfo:
            list(s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="p/f.bin"), "tok"))
        elapsed = time.monotonic() - started
        released.set()

    assert excinfo.value.status_code == 502
    assert len(seen) == 2
    assert elapsed < 2


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_failing_write_leaves_no_object_and_sends_no_delete(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    failed = b"<Error><Code>InternalError</Code><Message>boom</Message></Error>"
    with _store_server(lambda method, path, headers: (500, failed)) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint, s3_max_attempts=1)
        with pytest.raises(StorageError) as excinfo:
            s3.S3Backend().store(S3UploadTarget(bucket="proj", key_prefix="p/"), _uploads(("f", b"x")), "tok")

    assert excinfo.value.status_code == 502
    assert [r["method"] for r in seen] == ["PUT"]


@pytest.mark.usefixtures("no_proxy")
def test_s3_fetch_follows_listing_pages_and_streams_each_object(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3Coordinate
    from app.services.backends import s3

    objects = {"p/a.bin": b"A" * 3, "p/sub/b.bin": b"B" * (3 << 20)}
    ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'

    def answer(method, path, headers):
        if "list-type=2" in path:
            first = "continuation-token" not in path
            key = "p/a.bin" if first else "p/sub/b.bin"
            more = "<IsTruncated>true</IsTruncated><NextContinuationToken>t1</NextContinuationToken>" if first else ""
            entry = f"<Contents><Key>{key}</Key><Size>{len(objects[key])}</Size></Contents>"
            return 200, f"<ListBucketResult {ns}><Name>proj</Name>{more}{entry}</ListBucketResult>".encode()
        return 200, objects[path.removeprefix("/proj/")]

    with _store_server(answer) as (endpoint, seen):
        _store_settings(monkeypatch, endpoint)
        out = {
            n: (sz, b"".join(ch))
            for n, sz, ch in s3.S3Backend().fetch(S3Coordinate(bucket="proj", key="p", is_prefix=True), "tok")
        }

    assert out == {"a.bin": (3, b"AAA"), "sub/b.bin": (3 << 20, b"B" * (3 << 20))}
    assert [r["path"].split("?")[0] for r in seen] == ["/proj", "/proj/p/a.bin", "/proj", "/proj/p/sub/b.bin"]


def _dicom(study: str, series: str, sop: str) -> bytes:
    import pydicom

    ds = pydicom.dataset.Dataset()
    ds.SOPInstanceUID = sop
    ds.StudyInstanceUID = study
    ds.SeriesInstanceUID = series
    file_meta = pydicom.dataset.FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = pydicom.uid.SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = sop
    file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    fds = pydicom.dataset.FileDataset("x.dcm", ds, file_meta=file_meta, preamble=b"\x00" * 128)
    buf = io.BytesIO()
    fds.save_as(buf, write_like_original=False)
    return buf.getvalue()


@pytest.mark.parametrize("outcome, expected", [(403, 403), (503, 502), ("unreachable", 502)])
def test_pacs_store_maps_stow_failure_to_storage_error(monkeypatch, outcome, expected):
    pytest.importorskip("pydicom")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsUploadTarget
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    def _post(*args, **kwargs):
        if outcome == "unreachable":
            raise requests.ConnectionError("Connection refused")
        response = requests.Response()
        response.status_code = outcome
        response.url = "http://pacs/studies"
        return response

    monkeypatch.setattr(requests, "post", _post)

    with pytest.raises(StorageError) as excinfo:
        pacs.PacsBackend().store(
            PacsUploadTarget(pacs_id="http://pacs"),
            _uploads(("a.dcm", _dicom("1.2.3", "1.2.3.4", "1.2.3.4.5"))),
            "tok",
        )
    assert excinfo.value.status_code == expected


def test_pacs_store_stows_multipart_and_returns_one_coord_per_series(monkeypatch):
    pytest.importorskip("pydicom")
    pytest.importorskip("requests")
    import requests
    from app.models import PacsUploadTarget
    from app.services.backends import pacs

    captured: dict = {}

    class _Resp:
        def raise_for_status(self):
            pass

    def _fake_post(url, data=None, headers=None, timeout=None):
        captured.update(url=url, data=data, headers=headers)
        return _Resp()

    monkeypatch.setattr(requests, "post", _fake_post)

    # Two instances of the same series + one of another series.
    a = _dicom("study-1", "series-1", "1.1")
    b = _dicom("study-1", "series-1", "1.2")
    c = _dicom("study-1", "series-2", "2.1")

    coords = pacs.PacsBackend().store(
        PacsUploadTarget(pacs_id="http://pacs"),
        _uploads(("a.dcm", a), ("b.dcm", b), ("c.dcm", c)),
        "tok",
    )

    assert captured["url"] == "http://pacs/studies"
    assert 'type="application/dicom"' in captured["headers"]["Content-Type"]
    assert captured["headers"]["Authorization"] == "Bearer tok"
    # All three instances are in the STOW body.
    assert captured["data"].count(b"application/dicom") == 3
    # One coordinate per distinct series, study/series UIDs preserved.
    assert [(c.study_uid, c.series_uid) for c in coords] == [
        ("study-1", "series-1"),
        ("study-1", "series-2"),
    ]
    assert all(c.pacs_id == "http://pacs" and c.type == "pacs" for c in coords)


def test_s3_fetch_prefix_yields_structure_preserving_relpaths(monkeypatch):
    pytest.importorskip("boto3")

    from app.models import S3Coordinate
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
        "models/run-1/sub/": b"",  # directory marker -> skipped
    }
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    coord = S3Coordinate(bucket="proj", key="models/run-1/", is_prefix=True)
    out = {n: (sz, b"".join(ch)) for n, sz, ch in s3.S3Backend().fetch(coord, "tok")}

    assert out == {"model.bin": (7, b"weights"), "weights/layer1.bin": (2, b"L1")}


def test_folder_coordinate_materialises_nested_structure_under_entity(monkeypatch, tmp_path):
    """End-to-end wiring: a folder coordinate's nested objects survive the
    fetch -> entity-prefixed arcname -> stream_tar -> extract round-trip.

    Unlike PACS (flat instance names), an S3 folder yields sub-directory relpaths;
    this asserts the nested dirs land under ``<entity_id>/`` on extraction.
    """
    import io
    import tarfile

    pytest.importorskip("boto3")

    from app.models import S3Coordinate
    from app.services.archive import stream_tar
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
    }
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)

    coord = S3Coordinate(bucket="proj", key="models/run-1/", is_prefix=True)
    # Mirror api/v1._iter_files: prefix each relpath with the entity id.
    files = ((f"e1/{relpath}", size, chunks) for relpath, size, chunks in s3.S3Backend().fetch(coord, "tok"))
    archive = b"".join(stream_tar(files))

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        tar.extractall(path=tmp_path, filter="data")

    assert (tmp_path / "e1" / "model.bin").read_bytes() == b"weights"
    assert (tmp_path / "e1" / "weights" / "layer1.bin").read_bytes() == b"L1"


@pytest.mark.parametrize("cap, part_size", [(10 * 1024**3, 8 << 20), (100 * 1024**3, 10737419)])
def test_s3_store_part_size_follows_the_upload_cap(monkeypatch, cap, part_size):
    pytest.importorskip("boto3")
    from app.config import Settings
    from app.models import S3UploadTarget
    from app.services.backends import s3

    calls = []
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: _FakeS3())
    monkeypatch.setattr(s3, "_put_stream", lambda client, bucket, key, reader, size: calls.append((key, reader, size)))
    settings = Settings(max_upload_bytes=cap)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    reader = io.BytesIO(b"weights")
    s3.S3Backend().store(S3UploadTarget(bucket="proj", key_prefix="p/", unit="file"), [("m.bin", reader)], "tok")

    assert calls == [("p/m.bin", reader, part_size)]


class _Endless:
    """A request body that never ends; counts the parts read from it."""

    def __init__(self, fail_after=None):
        self.reads = 0
        self.fail_after = fail_after

    def read(self, size=-1):
        self.reads += 1
        if self.fail_after is not None and self.reads > self.fail_after:
            raise RuntimeError("client went away")
        return b"x" * size


@pytest.mark.parametrize(
    "length, expected", [(25, ["CreateMultipartUpload", "CompleteMultipartUpload"]), (9, ["PutObject"])]
)
def test_put_stream_uploads_parts_in_order(length, expected):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    data = bytes(range(length))
    s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10)

    assert client.objects == {"p/f.bin": data}
    assert [name for name, _ in client.calls] == expected


def test_put_stream_keeps_at_most_the_parallel_parts_in_memory(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    upload_part = client.upload_part
    in_flight, peak, lock, release = [0], [0], threading.Lock(), threading.Event()

    def slow_part(**params):
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        release.wait(5)
        with lock:
            in_flight[0] -= 1
        return upload_part(**params)

    monkeypatch.setattr(client, "upload_part", slow_part)
    reader = io.BytesIO(b"x" * 100)
    worker = threading.Thread(target=s3._put_stream, args=(client, "proj", "p/f.bin", reader, 10))
    worker.start()
    worker.join(0.5)  # the window is full and nothing completes: the loop must stop reading

    assert peak[0] == s3._PARALLEL_PARTS == 4
    assert reader.tell() == s3._PARALLEL_PARTS * 10
    release.set()
    worker.join(5)
    assert client.objects == {"p/f.bin": b"x" * 100}


def test_put_stream_failed_part_stops_reading_and_aborts(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    client = _FakeS3()
    upload_part, abort = client.upload_part, client.abort_multipart_upload
    in_flight: list = []
    in_flight_at_abort: list = []

    def failing_part(**params):
        if params["PartNumber"] == 2:
            raise _s3_error(500, "InternalError")
        in_flight.append(params["PartNumber"])
        time.sleep(0.2)  # still uploading when part 2 fails
        in_flight.remove(params["PartNumber"])
        return upload_part(**params)

    def recording_abort(**params):
        in_flight_at_abort.append(list(in_flight))
        return abort(**params)

    monkeypatch.setattr(client, "upload_part", failing_part)
    monkeypatch.setattr(client, "abort_multipart_upload", recording_abort)
    reader = _Endless()
    threads = threading.active_count()

    with pytest.raises(StorageError) as excinfo:
        s3._put_stream(client, "proj", "p/f.bin", reader, 10)

    assert excinfo.value.status_code == 502
    assert reader.reads <= s3._PARALLEL_PARTS + 2
    assert client.calls[-1] == ("AbortMultipartUpload", "p/f.bin")
    assert in_flight_at_abort == [[]]  # a part still uploading could land after the abort
    assert client.uploads == {} and client.objects == {}
    assert threading.active_count() == threads


def test_put_stream_reader_failure_aborts_the_upload():
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    with pytest.raises(RuntimeError, match="client went away"):
        s3._put_stream(client, "proj", "p/f.bin", _Endless(fail_after=3), 10)

    assert [name for name, _ in client.calls] == ["CreateMultipartUpload", "AbortMultipartUpload"]
    assert client.uploads == {} and client.objects == {}


@pytest.mark.parametrize(
    "completed, other", [(True, None), (False, None), (False, b"other")], ids=["went-through", "gone", "other-object"]
)
def test_put_stream_complete_retried_after_a_lost_reply(monkeypatch, completed, other):
    pytest.importorskip("boto3")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    client = _FakeS3()
    if other:
        client.objects["p/f.bin"] = other
    complete = client.complete_multipart_upload

    def reply_lost(**params):
        # What the SDK's retry of a Complete sees when the first one went through but its reply was lost.
        if completed:
            complete(**params)
        raise _s3_error(404, "NoSuchUpload")

    monkeypatch.setattr(client, "complete_multipart_upload", reply_lost)
    data = bytes(range(25))
    if completed:
        s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10)
        assert client.objects == {"p/f.bin": data}
    else:
        with pytest.raises(StorageError) as excinfo:
            s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10)
        assert excinfo.value.status_code == 502


def _small_parts(monkeypatch, s3, client):
    """Parts of 10 bytes so a test body of a few dozen bytes goes multipart."""
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)
    monkeypatch.setattr(s3, "_MIN_PART_SIZE", 10)
    settings = Settings(max_upload_bytes=1000)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)


class _FailingReader:
    """A file part whose client goes away after ``after`` reads (the endpoint then raises UploadAborted)."""

    def __init__(self, after):
        self.after = after

    def read(self, size=-1):
        if not self.after:
            raise RuntimeError("client went away")
        self.after -= 1
        return b"y" * size


@pytest.mark.parametrize(
    "failure",
    [
        "part-fails",
        "complete-fails",
        "small-file-put-fails",
        "client-leaves-in-a-part",
        "client-leaves-in-a-small-file",
    ],
)
def test_s3_store_failure_keeps_the_finished_files_and_deletes_nothing(monkeypatch, failure):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {"p/old.bin": b"earlier attempt"}
    _small_parts(monkeypatch, s3, client)
    put, part, complete = client.put_object, client.upload_part, client.complete_multipart_upload
    failing = {
        "part-fails": ("upload_part", lambda **p: _raise(500) if p["Key"] == "p/b.bin" else part(**p)),
        "complete-fails": (
            "complete_multipart_upload",
            lambda **p: _raise(500) if p["Key"] == "p/b.bin" else complete(**p),
        ),
        "small-file-put-fails": ("put_object", lambda **p: _raise(500) if p["Key"] == "p/b.bin" else put(**p)),
    }
    if failure in failing:
        monkeypatch.setattr(client, *failing[failure])
    second = {
        "small-file-put-fails": io.BytesIO(b"b"),
        "client-leaves-in-a-part": _FailingReader(after=2),
        "client-leaves-in-a-small-file": _FailingReader(after=0),
    }.get(failure, io.BytesIO(b"b" * 25))
    files = [("old.bin", io.BytesIO(b"this attempt")), ("a.bin", io.BytesIO(b"a" * 25)), ("b.bin", second)]

    with pytest.raises(Exception):
        s3.S3Backend().store(S3UploadTarget(bucket="proj", key_prefix="p/"), iter(files), "tok")

    # Finished files stay intact (one overwrote an earlier attempt's), the failed one is not there in any form.
    assert client.objects == {"p/old.bin": b"this attempt", "p/a.bin": b"a" * 25}
    assert client.uploads == {}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]
    multipart = failure in ("part-fails", "complete-fails", "client-leaves-in-a-part")
    assert (("AbortMultipartUpload", "p/b.bin") in client.calls) is multipart


def _raise(status):
    raise _s3_error(status, "InternalError")


@pytest.mark.parametrize("same_bytes", [True, False], ids=["identical-bytes", "different-bytes"])
@pytest.mark.parametrize("order", ["b-writes-k-first", "a-writes-k-first"])
def test_s3_store_two_uploads_to_one_prefix_keep_what_the_successful_one_wrote(monkeypatch, order, same_bytes):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)
    target = S3UploadTarget(bucket="proj", key_prefix="p/")
    a_bytes, b_bytes = (b"same", b"same") if same_bytes else (b"A", b"B")

    def a_uploads():  # upload A writes k.txt and gets its answer
        assert s3.S3Backend().store(target, _uploads(("k.txt", a_bytes)), "tok")

    class _AThenB:
        """B's k.txt, read only after A has written k.txt: B's write of k lands last."""

        def read(self, size=-1):
            a_uploads()
            self.read = io.BytesIO(b_bytes).read
            return self.read(size)

    class _AThenDrop:
        def read(self, size=-1):
            a_uploads()
            raise RuntimeError("client went away")

    if order == "b-writes-k-first":
        files = [("k.txt", io.BytesIO(b_bytes)), ("z.bin", _AThenDrop())]
    else:
        files = [("k.txt", _AThenB()), ("z.bin", _FailingReader(after=0))]
    with pytest.raises(RuntimeError, match="client went away"):
        s3.S3Backend().store(target, iter(files), "tok")

    # Nothing is deleted: k.txt holds the last complete write, A's when A wrote last, else B's (same bytes on a retry).
    assert client.objects == {"p/k.txt": a_bytes if order == "b-writes-k-first" else b_bytes}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


def test_s3_store_file_unit_keeps_the_first_object_when_a_second_arrives(monkeypatch):
    pytest.importorskip("boto3")
    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda token, endpoint: client)
    target = S3UploadTarget(bucket="proj", key_prefix="p/", unit="file")
    with pytest.raises(ValueError, match="exactly one file"):
        s3.S3Backend().store(target, iter(_uploads(("a", b"1"), ("b", b"2"))), "tok")

    assert client.objects == {"p/a": b"1"}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


@pytest.mark.parametrize("over", [0, 1], ids=["at-the-budget", "one-byte-over"])
def test_pacs_store_refuses_more_than_it_buffers(monkeypatch, over):
    pytest.importorskip("pydicom")
    requests = pytest.importorskip("requests")
    from app.models import PacsUploadTarget
    from app.services.backends import pacs
    from app.services.backends.base import StorageError

    a, b = _dicom("1.2.3", "1.2.3.4", "1.2.3.4.5"), _dicom("1.2.3", "1.2.3.4", "1.2.3.4.6")
    monkeypatch.setattr(pacs, "_MAX_STOW_BYTES", len(a) + len(b) - over, raising=False)
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: SimpleNamespace(raise_for_status=lambda: None))

    def upload():
        return pacs.PacsBackend().store(
            PacsUploadTarget(pacs_id="http://pacs"), _uploads(("a.dcm", a), ("b.dcm", b)), "tok"
        )

    if not over:
        assert [c.series_uid for c in upload()] == ["1.2.3.4"]
        return
    with pytest.raises(StorageError) as excinfo:
        upload()
    assert excinfo.value.status_code == 413
    assert excinfo.value.detail == f"PACS uploads are buffered and limited to {len(a) + len(b) - 1} bytes"
