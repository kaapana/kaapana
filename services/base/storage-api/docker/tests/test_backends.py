"""Tests for the highest-bug-density parse paths in the store backends.

These exercise the WADO multipart parse (PACS) and the STS XML credential parse
(S3) against canned responses. They require the heavy store deps, so they are
skipped automatically in the bare venv and run in the container/CI image.
"""

import io
import socket
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest


@contextmanager
def _sts_server(status: int, body: str):
    """Answer every POST with ``status``/``body``; yield the endpoint and the requests as sent on the wire."""
    seen: list = []
    payload = body.encode()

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
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def no_proxy(monkeypatch):
    """Keep requests from routing the loopback STS fakes through a proxy taken from the environment."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.mark.usefixtures("no_proxy")
def test_sts_rejection_is_401_and_token_stays_out_of_url_and_error() -> None:
    pytest.importorskip("minio")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    token = "secret.jwt&DurationSeconds=900"  # an "&" must not inject STS parameters
    with _sts_server(400, "<ErrorResponse/>") as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            s3._minio_client(token, endpoint)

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
    pytest.importorskip("minio")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with _sts_server(status, body) as (endpoint, _):
        with pytest.raises(StorageError) as excinfo:
            s3._minio_client("tok", endpoint)
    assert excinfo.value.status_code == 502


@pytest.mark.usefixtures("no_proxy")
def test_sts_unreachable_is_502_without_token_in_error() -> None:
    pytest.importorskip("minio")
    pytest.importorskip("requests")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        endpoint = f"127.0.0.1:{sock.getsockname()[1]}"
    token = "secret.jwt"
    with pytest.raises(StorageError) as excinfo:
        s3._minio_client(token, endpoint)

    assert excinfo.value.status_code == 502
    assert "secret" not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.usefixtures("no_proxy")
def test_s3_sts_xml_parse_and_client_wiring(monkeypatch) -> None:
    pytest.importorskip("minio")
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

    minio_args: dict = {}

    class _FakeMinio:
        def __init__(self, endpoint, access_key, secret_key, session_token, secure):
            minio_args.update(
                endpoint=endpoint,
                access_key=access_key,
                secret_key=secret_key,
                session_token=session_token,
                secure=secure,
            )

    monkeypatch.setattr("minio.Minio", _FakeMinio)

    with _sts_server(200, xml) as (endpoint, seen):
        s3._minio_client("web-token", endpoint)

    [request] = seen
    assert "web-token" not in request["path"]
    assert parse_qs(request["body"])["WebIdentityToken"] == ["web-token"]
    assert minio_args["endpoint"] == endpoint
    assert minio_args["access_key"] == "AK"
    assert minio_args["secret_key"] == "SK"
    assert minio_args["session_token"] == "ST"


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


class _FakeMinio:
    """Minimal in-memory MinIO stand-in: put/stat/list/stream of objects by key."""

    def __init__(self):
        self.objects: dict = {}

    def put_object(self, bucket, key, data, length):
        self.objects[key] = data.read()

    def list_objects(self, bucket, prefix="", recursive=False):
        class _Obj:
            def __init__(self, name, size):
                self.object_name = name
                self.size = size

        return [_Obj(k, len(self.objects[k])) for k in sorted(self.objects) if k.startswith(prefix)]

    def stat_object(self, bucket, key):
        return SimpleNamespace(size=len(self.objects[key]))

    def get_object(self, bucket, key):
        payload = self.objects[key]

        class _Resp:
            headers = {"Content-Length": str(len(payload))}

            def stream(self_inner, amt=None, decode_content=None):
                # Emit in (up to) two chunks to exercise multi-chunk streaming.
                if not payload:
                    return
                mid = max(1, len(payload) // 2)
                yield payload[:mid]
                if payload[mid:]:
                    yield payload[mid:]

            def close(self_inner):
                pass

            def release_conn(self_inner):
                pass

        return _Resp()


def test_s3_fetch_single_object_yields_basename(monkeypatch):
    pytest.importorskip("minio")

    from app.models import S3Coordinate
    from app.services.backends import s3

    client = _FakeMinio()
    client.objects = {"single/report.txt": b"hello"}
    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: client)

    coord = S3Coordinate(bucket="proj", key="single/report.txt")
    out = [(n, sz, b"".join(ch)) for n, sz, ch in s3.S3Backend().fetch(coord, "tok")]

    assert out == [("report.txt", 5, b"hello")]


def test_s3_store_folder_preserves_structure_and_returns_one_prefix_coord(monkeypatch):
    pytest.importorskip("minio")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeMinio()
    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: client)

    # Default unit == "folder"; a file in a sub-directory must keep its relpath.
    target = S3UploadTarget(bucket="proj", key_prefix="models/run-1")
    coords = s3.S3Backend().store(
        target,
        [("model.bin", b"weights"), ("weights/layer1.bin", b"L1")],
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
    pytest.importorskip("minio")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    client = _FakeMinio()
    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: client)

    target = S3UploadTarget(bucket="proj", key_prefix="single/", unit="file")
    coords = s3.S3Backend().store(target, [("report.txt", b"hello")], "tok")

    assert client.objects == {"single/report.txt": b"hello"}
    assert len(coords) == 1
    assert coords[0].key == "single/report.txt"
    assert coords[0].is_prefix is False


def test_s3_store_file_unit_rejects_multiple_files(monkeypatch):
    pytest.importorskip("minio")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: _FakeMinio())
    target = S3UploadTarget(bucket="proj", unit="file")
    with pytest.raises(ValueError, match="exactly one file"):
        s3.S3Backend().store(target, [("a", b"1"), ("b", b"2")], "tok")


def test_s3_store_folder_rejects_empty_prefix(monkeypatch):
    pytest.importorskip("minio")

    from app.models import S3UploadTarget
    from app.services.backends import s3

    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: _FakeMinio())
    # A folder coordinate over an empty prefix would list the whole bucket on fetch.
    target = S3UploadTarget(bucket="proj", key_prefix="", unit="folder")
    with pytest.raises(ValueError, match="non-empty key_prefix"):
        s3.S3Backend().store(target, [("a", b"1")], "tok")


def test_s3_store_requires_access_token() -> None:
    pytest.importorskip("minio")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(S3UploadTarget(bucket="b"), [("f", b"x")], None)
    assert excinfo.value.status_code == 401


def test_s3_fetch_requires_access_token() -> None:
    pytest.importorskip("minio")
    from app.models import S3Coordinate
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    with pytest.raises(StorageError) as excinfo:
        list(s3.S3Backend().fetch(S3Coordinate(bucket="b", key="k"), None))
    assert excinfo.value.status_code == 401


def _s3_error(status: int, code: str):
    """Build a real ``minio.error.S3Error`` with a stub HTTP response."""
    from minio.error import S3Error

    return S3Error(
        response=type("_Resp", (), {"status": status})(),
        code=code,
        message=f"{code}.",
        resource="/proj/p/f.bin",
        request_id="req-1",
        host_id="host-1",
    )


def test_s3_store_translates_access_denied_to_storage_error(monkeypatch):
    """The bug: a MinIO AccessDenied (S3Error) used to escape store() and
    surface as a 500. It must now become a StorageError carrying the 403."""
    pytest.importorskip("minio")

    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    class _DenyingMinio:
        def put_object(self, bucket, key, data, length):
            raise _s3_error(403, "AccessDenied")

    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: _DenyingMinio())
    target = S3UploadTarget(bucket="proj", key_prefix="p/", unit="file")

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(target, [("f.bin", b"x")], "tok")
    assert excinfo.value.status_code == 403


@pytest.mark.parametrize("error", ["S3Error", "InvalidResponseError", "retried-503", "dropped-connection"])
def test_s3_store_maps_upstream_failure_to_502(monkeypatch, error):
    pytest.importorskip("minio")
    from app.models import S3UploadTarget
    from app.services.backends import s3
    from app.services.backends.base import StorageError
    from minio.error import InvalidResponseError
    from urllib3 import HTTPConnectionPool
    from urllib3.exceptions import MaxRetryError, ProtocolError, ResponseError

    # minio's urllib3 pool retries 5xx and dropped connections on PUT/GET, then raises MaxRetryError.
    pool = HTTPConnectionPool("minio", 9000)
    raised = {
        "S3Error": _s3_error(500, "InternalError"),
        "InvalidResponseError": InvalidResponseError(502, "text/html", "<html>Bad Gateway</html>"),
        "retried-503": MaxRetryError(pool, "/proj/p/f.bin", ResponseError("too many 503 error responses")),
        "dropped-connection": MaxRetryError(pool, "/proj/p/f.bin", ProtocolError("Connection aborted.")),
    }[error]

    class _FailingMinio:
        def put_object(self, bucket, key, data, length):
            raise raised

    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: _FailingMinio())
    target = S3UploadTarget(bucket="proj", key_prefix="p/", unit="file")

    with pytest.raises(StorageError) as excinfo:
        s3.S3Backend().store(target, [("f.bin", b"x")], "tok")
    assert excinfo.value.status_code == 502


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
            [("a.dcm", _dicom("1.2.3", "1.2.3.4", "1.2.3.4.5"))],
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
        [("a.dcm", a), ("b.dcm", b), ("c.dcm", c)],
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
    pytest.importorskip("minio")

    from app.models import S3Coordinate
    from app.services.backends import s3

    client = _FakeMinio()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
        "models/run-1/sub/": b"",  # directory marker -> skipped
    }
    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: client)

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

    pytest.importorskip("minio")

    from app.models import S3Coordinate
    from app.services.archive import stream_tar
    from app.services.backends import s3

    client = _FakeMinio()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
    }
    monkeypatch.setattr(s3, "_minio_client", lambda token, endpoint: client)

    coord = S3Coordinate(bucket="proj", key="models/run-1/", is_prefix=True)
    # Mirror api/v1._iter_files: prefix each relpath with the entity id.
    files = ((f"e1/{relpath}", size, chunks) for relpath, size, chunks in s3.S3Backend().fetch(coord, "tok"))
    archive = b"".join(stream_tar(files))

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        tar.extractall(path=tmp_path, filter="data")

    assert (tmp_path / "e1" / "model.bin").read_bytes() == b"weights"
    assert (tmp_path / "e1" / "weights" / "layer1.bin").read_bytes() == b"L1"
