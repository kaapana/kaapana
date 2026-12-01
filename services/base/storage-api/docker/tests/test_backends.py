"""Tests for the store backends: S3 against a fake client or a local HTTP server, PACS against canned answers."""

import functools
import hashlib
import io
import logging
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from app.config import Settings
from app.models import PacsLocator, S3Locator
from app.registry import PacsStore, S3Store
from conftest import MINIO, dicom_file


def _store(**overrides) -> S3Store:
    return S3Store.model_validate({**MINIO, **overrides})


def _backend(monkeypatch, client, **store):
    from app.services.backends import s3

    monkeypatch.setattr(s3, "_s3_client", lambda config: client)
    return s3.S3Backend(_store(**store))


def _pacs():
    from app.services.backends import pacs

    return pacs.PacsBackend(PacsStore(id="dcm4chee", type="pacs", dicomweb_url="http://pacs/rs"))


_SERIES = PacsLocator(study_uid="1.2", series_uid="1.2.3")


@pytest.fixture
def no_proxy(monkeypatch):
    """Keep clients from routing requests to the loopback fakes through a proxy taken from the environment."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def test_s3_client_signs_with_the_store_credentials_and_settings(monkeypatch) -> None:
    pytest.importorskip("boto3")
    from unittest import mock

    from app.services.backends import s3

    client_args: dict = {}
    client = mock.MagicMock()
    monkeypatch.setattr("boto3.session.Session.client", lambda self, *a, **kw: client_args.update(kw) or client)

    s3._s3_client(_store(region="eu-test-1", connect_timeout=7, read_timeout=11, max_attempts=5))

    assert client_args["endpoint_url"] == "http://minio:9000"
    assert client_args["region_name"] == "eu-test-1"
    assert client_args["aws_access_key_id"] == "access-key-7f3a"
    assert client_args["aws_secret_access_key"] == "secret-key-7f3a"
    assert "aws_session_token" not in client_args
    config = client_args["config"]
    assert (config.connect_timeout, config.read_timeout) == (7, 11)
    assert config.retries == {"mode": "standard", "total_max_attempts": 5}
    assert (config.s3, config.signature_version) == ({"addressing_style": "path"}, "s3v4")
    assert config.request_checksum_calculation == config.response_checksum_validation == "when_required"
    assert client.meta.events.register_last.call_args.args[0] == "before-sign.s3"


def test_store_timeouts_and_attempts_default_per_store() -> None:
    store = _store()

    assert (store.connect_timeout, store.read_timeout, store.max_attempts) == (10, 60, 4)


class _FakeSession:
    """Stand-in for ``requests.Session`` routing ``get`` to a test handler."""

    def __init__(self, get):
        self.get = get
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        self.closed = True


def test_pacs_fetch_yields_one_named_file_per_instance(monkeypatch) -> None:
    pydicom = pytest.importorskip("pydicom")
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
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
        status_code = 200
        headers = CaseInsensitiveDict({"Content-Type": f"multipart/related; boundary={boundary}"})
        content = body

        def raise_for_status(self):
            pass

    requested: list = []

    def _fake_get(url, **kwargs):
        requested.append((url, kwargs))
        if url.endswith("/instances"):
            offset = int(kwargs["params"].get("offset", 0))
            page = [{"00080018": {"Value": ["1.2.3.4"]}}] if offset == 0 else []
            return _QidoResp(page)
        return _InstanceResp()

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    out = [(n, sz, b"".join(ch)) for n, sz, ch in _pacs().fetch(_SERIES)]

    assert out == [("1.2.3.4.dcm", len(dicom_bytes), dicom_bytes)]
    assert [url for url, _ in requested] == [
        "http://pacs/rs/studies/1.2/series/1.2.3/instances",
        "http://pacs/rs/studies/1.2/series/1.2.3/instances",
        "http://pacs/rs/studies/1.2/series/1.2.3/instances/1.2.3.4",
    ]
    assert not [kwargs for _, kwargs in requested if "headers" in kwargs]  # storage-api's own access: no token


def test_pacs_fetch_pages_qido_beyond_server_cap(monkeypatch) -> None:
    """A server that caps each QIDO page below the requested limit must not
    truncate the series — paging by actual returned count fetches them all."""
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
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
        status_code = 200

        def __init__(self, sop):
            self.headers = CaseInsensitiveDict({"Content-Type": "multipart/related; boundary=B"})
            self.content = _multipart(f"dcm-{sop}".encode())

        def raise_for_status(self):
            pass

    def _fake_get(url, params=None, timeout=None):
        if url.endswith("/instances"):
            offset = int((params or {}).get("offset", 0))
            return _Qido(all_uids[offset : offset + 2])  # server caps at 2 / page
        return _Inst(url.rsplit("/", 1)[-1])

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    out = [(n, sz, b"".join(ch)) for n, sz, ch in _pacs().fetch(_SERIES)]

    assert [n for n, _, _ in out] == [f"{u}.dcm" for u in all_uids]
    assert out[0] == ("1.2.0.dcm", len(b"dcm-1.2.0"), b"dcm-1.2.0")


def test_pacs_fetch_raises_on_missing_sop_uid(monkeypatch) -> None:
    """A QIDO entry without a SOPInstanceUID is a loud failure, not a silent skip."""
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    class _Qido:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080016": {"Value": ["x"]}}]  # SOPClassUID, no 00080018

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(lambda *a, **k: _Qido()))

    with pytest.raises(StorageError) as excinfo:
        list(_pacs().fetch(_SERIES))
    assert excinfo.value.status_code == 502
    assert excinfo.value.detail == "QIDO listing has an entry without a SOPInstanceUID"


@pytest.mark.parametrize("sop_uid", ["../../studies", "1.2/x", "1..2", "", 7, "1.2?x=1"])
def test_pacs_fetch_refuses_a_listed_sop_uid_that_is_no_dicom_uid(monkeypatch, sop_uid) -> None:
    """It would go into an instance URL and an archive member name."""
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    requested: list = []

    class _Qido:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080018": {"Value": [sop_uid]}}]

    def _get(url, **kwargs):
        requested.append(url)
        return _Qido()

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_get))

    with pytest.raises(StorageError) as excinfo:
        list(_pacs().fetch(_SERIES))
    assert (excinfo.value.status_code, excinfo.value.detail) == (502, "QIDO listing has an invalid SOPInstanceUID")
    assert requested == ["http://pacs/rs/studies/1.2/series/1.2.3/instances"]


def test_pacs_fetch_raises_when_series_lists_no_instances(monkeypatch) -> None:
    """An empty series is never a successful download."""
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    class _NoContent:
        status_code = 204

        def raise_for_status(self):
            raise AssertionError("raise_for_status must not be called on 204")

        def json(self):
            raise AssertionError("204 has no body")

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(lambda *a, **k: _NoContent()))

    with pytest.raises(StorageError) as excinfo:
        list(_pacs().fetch(_SERIES))
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "No instances in series 1.2.3"


@pytest.mark.parametrize(
    "failing, outcome, expected",
    [
        ("qido", 403, 502),
        ("qido", 404, 502),  # no listing at that path: a misconfigured store, not a missing series
        ("qido", 503, 502),
        ("qido", "unreachable", 502),
        ("wado", 403, 502),
        ("wado", 404, 404),  # the instance the listing just named is gone
    ],
)
def test_pacs_fetch_maps_a_failed_request_to_502_and_a_vanished_instance_to_404(
    monkeypatch, failing, outcome, expected
) -> None:
    """storage-api reaches the PACS with its own access: no PACS answer is the caller's fault."""
    pytest.importorskip("requests")
    import json

    import requests
    from app.services.backends.base import StorageError

    def _get(url, **kwargs):
        response = requests.Response()
        response.url = url
        if failing == "wado" and url.endswith("/instances"):
            listed = [] if kwargs["params"]["offset"] else [{"00080018": {"Value": ["1.2.3.4"]}}]
            response.status_code, response._content = 200, json.dumps(listed).encode()
        elif outcome == "unreachable":
            raise requests.ConnectionError("Connection refused")
        else:
            response.status_code = outcome
        return response

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_get))

    with pytest.raises(StorageError) as excinfo:
        list(_pacs().fetch(_SERIES))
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

    with pytest.raises(StorageError) as excinfo:
        list(_pacs().fetch(_SERIES))
    assert (excinfo.value.status_code, excinfo.value.detail) == (502, detail)


def test_pacs_fetch_stops_when_server_ignores_offset(monkeypatch) -> None:
    """A server that returns the same page for every offset must not loop forever."""
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from requests.structures import CaseInsensitiveDict

    qido_calls = {"n": 0}

    class _Qido:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"00080018": {"Value": [u]}} for u in ("1.2.0", "1.2.1")]

    class _Inst:
        status_code = 200
        headers = CaseInsensitiveDict({"Content-Type": "multipart/related; boundary=B"})
        content = b"--B\r\nContent-Type: application/dicom\r\n\r\nd\r\n--B--\r\n"

        def raise_for_status(self):
            pass

    def _fake_get(url, params=None, timeout=None):
        if url.endswith("/instances"):
            qido_calls["n"] += 1
            return _Qido()
        return _Inst()

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_fake_get))

    names = [n for n, _, _ in _pacs().fetch(_SERIES)]

    assert names == ["1.2.0.dcm", "1.2.1.dcm"]
    assert qido_calls["n"] == 2  # first page adds two, the repeat adds none


def _series_listing(uids, requested: list):
    """A PACS ``get`` whose series lists ``uids`` and that fails the test on any other request."""
    import json

    import requests

    def _get(url, params=None, timeout=None):
        requested.append(url)
        assert url.endswith("/instances"), f"{url} was retrieved"
        response = requests.Response()
        listed = [] if params["offset"] else [{"00080018": {"Value": [uid]}} for uid in uids]
        response.status_code, response._content = 200, json.dumps(listed).encode()
        return response

    return _get


def test_pacs_list_files_names_the_instances_by_qido_without_sizes_and_retrieves_none(monkeypatch) -> None:
    pytest.importorskip("requests")
    import requests

    requested: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_series_listing(["1.2.3.1", "1.2.3.2"], requested)))

    assert _pacs().list_files(_SERIES) == [("1.2.3.1.dcm", None), ("1.2.3.2.dcm", None)]
    assert set(requested) == {"http://pacs/rs/studies/1.2/series/1.2.3/instances"}


def test_pacs_list_files_of_a_series_without_instances_is_empty(monkeypatch) -> None:
    pytest.importorskip("requests")
    import requests

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_series_listing([], [])))

    assert _pacs().list_files(_SERIES) == []


@pytest.mark.parametrize("status", [403, 404, 503])
def test_pacs_list_files_maps_a_failed_listing_to_502(monkeypatch, status) -> None:
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    def _get(url, **kwargs):
        response = requests.Response()
        response.status_code, response.url = status, url
        return response

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_get))

    with pytest.raises(StorageError) as excinfo:
        _pacs().list_files(_SERIES)
    assert excinfo.value.status_code == 502


def _wado(content: bytes, requested: list, status: int = 200):
    """A PACS ``get`` that answers each WADO-RS retrieve with ``content`` as a DICOM multipart, or ``status``."""
    import requests

    def _get(url, **kwargs):
        requested.append(url)
        response = requests.Response()
        response.status_code, response.url = status, url
        response.headers["Content-Type"] = "multipart/related; boundary=B"
        response._content = b"--B\r\nContent-Type: application/dicom\r\n\r\n" + content + b"\r\n--B--\r\n"
        return response

    return _get


def test_pacs_open_file_retrieves_the_instance_from_the_location_series(monkeypatch) -> None:
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests

    requested: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_wado(b"dicom", requested)))

    size, chunks = _pacs().open_file(_SERIES, "1.2.3.4.dcm")

    assert (size, b"".join(chunks)) == (5, b"dicom")
    assert requested == ["http://pacs/rs/studies/1.2/series/1.2.3/instances/1.2.3.4"]


def test_pacs_open_file_of_an_instance_not_in_the_series_is_404(monkeypatch) -> None:
    pytest.importorskip("requests_toolbelt")
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_wado(b"", [], status=404)))

    with pytest.raises(StorageError) as excinfo:
        _pacs().open_file(_SERIES, "1.2.3.9.dcm")
    assert excinfo.value.status_code == 404


@pytest.mark.parametrize(
    "path", ["1.2.3.4", "1.2.3.4.DCM", "1.2.3.4.dcm.dcm", ".dcm", "x.dcm", "1..2.dcm", "../1.2.dcm", "1.2/3.dcm"]
)
def test_pacs_open_file_of_a_name_that_is_no_instance_file_is_404_without_a_request(monkeypatch, path) -> None:
    pytest.importorskip("requests")
    import requests
    from app.services.backends.base import StorageError

    requested: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_wado(b"dicom", requested)))

    with pytest.raises(StorageError) as excinfo:
        _pacs().open_file(_SERIES, path)
    assert excinfo.value.status_code == 404
    assert requested == []


_STOW_STUDY, _STOW_SERIES = "1.2.826.0.1.7", "1.2.826.0.1.7.1"


def _instances(*numbers):
    return [(f"{n}.dcm", dicom_file(_STOW_STUDY, _STOW_SERIES, f"{_STOW_SERIES}.{n}")) for n in numbers]


def test_pacs_store_stows_each_file_as_one_instance_and_returns_the_series(pacs):
    files = _instances(1, 2)
    readers = [(name, io.BytesIO(data)) for name, data in files]

    locator = _pacs().store(None, "folder", False, readers)

    assert locator == PacsLocator(study_uid=_STOW_STUDY, series_uid=_STOW_SERIES)
    assert [url for url, _, _ in pacs.posts] == ["http://pacs/rs/studies"] * 2
    assert [headers["Accept"] for _, headers, _ in pacs.posts] == ["application/dicom+json"] * 2
    assert pacs.instances() == [data for _, data in files]
    assert [reader.read() for _, reader in readers] == [b"", b""]  # each read to its end


def test_pacs_store_sends_an_instance_while_reading_it(pacs):
    """Only the start of a file, to past its series UID, is buffered; the rest goes out as it is read."""
    data = dicom_file(_STOW_STUDY, _STOW_SERIES, f"{_STOW_SERIES}.1", pixels=b"\0" * (3 << 20))
    reader = io.BytesIO(data)
    read_when_sent: list = []
    pacs.on_chunk = lambda chunk: read_when_sent.append(reader.tell())

    _pacs().store(None, "folder", False, [("a.dcm", reader)])

    assert read_when_sent[0] == 64 << 10  # the first bytes left with one read of 64 KiB of a 3 MiB file
    assert pacs.instances() == [data]


@pytest.mark.parametrize("cap, refused", [(1 << 20, False), (256, True)])
def test_pacs_store_reads_a_header_in_doubling_steps_up_to_a_cap(monkeypatch, pacs, cap, refused):
    from app.services.backends import pacs as pacs_backend
    from app.services.backends.base import StorageError

    monkeypatch.setattr(pacs_backend, "_HEADER_STEP", 64)  # the series UID lies some 450 bytes in
    monkeypatch.setattr(pacs_backend, "_MAX_HEADER_BYTES", cap)
    [(name, data)] = _instances(1)

    if refused:
        with pytest.raises(StorageError) as excinfo:
            _pacs().store(None, "folder", False, [(name, io.BytesIO(data))])
        assert excinfo.value.status_code == 422
        assert pacs.posts == []
    else:
        _pacs().store(None, "folder", False, [(name, io.BytesIO(data))])
        assert pacs.instances() == [data]


@pytest.mark.parametrize(
    "second",
    [b"no DICOM " * 20_000, dicom_file(_STOW_STUDY, "", "1.2.3"), dicom_file(_STOW_STUDY, "1.2..3", "1.2.3")],
    ids=["not-dicom", "no-series-uid", "invalid-series-uid"],
)
def test_pacs_store_refuses_a_file_that_is_no_dicom_instance_with_its_uids_with_422(pacs, second):
    from app.services.backends.base import StorageError

    reader = io.BytesIO(second)
    with pytest.raises(StorageError) as excinfo:
        _pacs().store(None, "folder", False, _uploads(*_instances(1)) + [("b.dcm", reader)])

    assert (excinfo.value.status_code, excinfo.value.detail) == (
        422,
        "b.dcm is no DICOM file with a study and a series instance UID",
    )
    assert len(pacs.instances()) == 1  # the PACS keeps the instance sent before
    assert reader.tell() <= 64 << 10  # nothing read beyond the header


def test_pacs_store_refuses_a_file_of_another_series_with_422(pacs):
    from app.services.backends.base import StorageError

    other = ("b.dcm", dicom_file(_STOW_STUDY, f"{_STOW_SERIES}9", f"{_STOW_SERIES}9.1"))
    with pytest.raises(StorageError) as excinfo:
        _pacs().store(None, "folder", False, _uploads(*_instances(1), other))

    assert (excinfo.value.status_code, excinfo.value.detail) == (
        422,
        f"b.dcm is not in the series of the upload's first file, {_STOW_SERIES}",
    )
    assert len(pacs.instances()) == 1


_FAILED = {"00081198": {"vr": "SQ", "Value": [{"00081197": {"vr": "US", "Value": [0xC499]}}]}}
_WARNED = {"00081199": {"vr": "SQ", "Value": [{"00081196": {"vr": "US", "Value": [0xB000]}}]}}


@pytest.mark.parametrize(
    "status, answer, outcome",
    [
        (200, {}, None),
        (202, _WARNED, None),
        (202, _FAILED, (409, "The PACS refused a.dcm (failure reason 0xC499)")),
        (409, _FAILED, (409, "The PACS refused a.dcm (failure reason 0xC499)")),
        (409, {}, (409, "The PACS refused a.dcm")),
        (403, {}, (502, "DICOMweb STOW-RS answered HTTP 403")),
        (404, {}, (502, "DICOMweb STOW-RS answered HTTP 404")),
        (503, {}, (502, "DICOMweb STOW-RS answered HTTP 503")),
        (204, {}, (502, "DICOMweb STOW-RS answered HTTP 204")),
        (302, {}, (502, "DICOMweb STOW-RS answered HTTP 302")),
    ],
)
def test_pacs_store_maps_the_stow_answer(pacs, status, answer, outcome):
    from app.services.backends.base import StorageError

    pacs.status, pacs.answer = status, answer
    files = [("a.dcm", io.BytesIO(_instances(1)[0][1]))]

    if outcome is None:
        assert _pacs().store(None, "folder", False, files).series_uid == _STOW_SERIES
    else:
        with pytest.raises(StorageError) as excinfo:
            _pacs().store(None, "folder", False, files)
        assert (excinfo.value.status_code, excinfo.value.detail) == outcome


def test_pacs_store_lets_an_aborted_upload_propagate(pacs):
    from app.services.upload import UploadAborted

    data = dicom_file(_STOW_STUDY, _STOW_SERIES, f"{_STOW_SERIES}.1", pixels=b"\0" * (2 << 20))

    class _Leaves:
        def __init__(self):
            self.data = io.BytesIO(data)

        def read(self, size=-1):
            if self.data.tell() > 1 << 20:
                raise UploadAborted("The upload ended before its last file was complete")
            return self.data.read(size)

    with pytest.raises(UploadAborted):
        _pacs().store(None, "folder", False, [("a.dcm", _Leaves())])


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
    """Minimal in-memory stand-in for a botocore S3 client: put/list/get of objects by key, with user metadata,
    S3's ETags, its conditional writes and its ranged, conditional reads. ``calls`` records the writes, ``reads``
    each HEAD, listing and GET (with its byte range, None for the whole object)."""

    def __init__(self):
        self.objects: dict = {}
        self.metadata: dict = {}
        self.etags: dict = {}
        self.closed: list = []
        self.uploads: dict = {}
        self.calls: list = []
        self.reads: list = []
        self.buckets: set = set()

    def _etag(self, key):
        return self.etags.get(key) or f'"{hashlib.md5(self.objects[key]).hexdigest()}"'

    def _check_condition(self, params):
        key = params["Key"]
        if params.get("IfNoneMatch") == "*" and key in self.objects:
            raise _s3_error(412, "PreconditionFailed")
        if "IfMatch" in params:
            if key not in self.objects:
                raise _s3_error(404, "NoSuchKey")
            if params["IfMatch"] != self._etag(key):
                raise _s3_error(412, "PreconditionFailed")

    def create_bucket(self, **params):
        _checked("CreateBucket", **params)
        self.calls.append(("CreateBucket", params["Bucket"]))
        if params["Bucket"] in self.buckets:
            raise _s3_error(409, "BucketAlreadyOwnedByYou")
        self.buckets.add(params["Bucket"])

    def put_object(self, **params):
        _checked("PutObject", **params)
        self._check_condition(params)
        self.calls.append(("PutObject", params["Key"]))
        self.objects[params["Key"]] = params["Body"]
        self.metadata[params["Key"]] = params.get("Metadata", {})
        self.etags.pop(params["Key"], None)
        return {"ETag": self._etag(params["Key"])}

    def create_multipart_upload(self, **params):
        _checked("CreateMultipartUpload", **params)
        upload_id = f"u{len(self.uploads)}"
        self.uploads[upload_id] = {"metadata": params.get("Metadata", {})}
        self.calls.append(("CreateMultipartUpload", params["Key"]))
        return {"UploadId": upload_id}

    def upload_part(self, **params):
        _checked("UploadPart", **params)
        self.uploads[params["UploadId"]][params["PartNumber"]] = params["Body"]
        return {"ETag": f'"{hashlib.md5(params["Body"]).hexdigest()}"'}

    def complete_multipart_upload(self, **params):
        _checked("CompleteMultipartUpload", **params)
        self._check_condition(params)
        parts = self.uploads.pop(params["UploadId"])
        metadata = parts.pop("metadata")
        listed = params["MultipartUpload"]["Parts"]
        assert [p["PartNumber"] for p in listed] == sorted(parts)
        assert all(p["ETag"] == f'"{hashlib.md5(parts[p["PartNumber"]]).hexdigest()}"' for p in listed)
        self.calls.append(("CompleteMultipartUpload", params["Key"]))
        self.objects[params["Key"]] = b"".join(parts[n] for n in sorted(parts))
        self.metadata[params["Key"]] = metadata
        digests = b"".join(hashlib.md5(parts[n]).digest() for n in sorted(parts))
        self.etags[params["Key"]] = f'"{hashlib.md5(digests).hexdigest()}-{len(parts)}"'
        return {"ETag": self._etag(params["Key"])}

    def abort_multipart_upload(self, **params):
        _checked("AbortMultipartUpload", **params)
        self.uploads.pop(params["UploadId"])
        self.calls.append(("AbortMultipartUpload", params["Key"]))

    def head_object(self, **params):
        _checked("HeadObject", **params)
        self.reads.append(("HeadObject", params["Key"]))
        if params["Key"] not in self.objects:
            raise _s3_error(404, "404")
        return {
            "ContentLength": len(self.objects[params["Key"]]),
            "ETag": self._etag(params["Key"]),
            "Metadata": self.metadata.get(params["Key"], {}),
        }

    def delete_object(self, **params):
        _checked("DeleteObject", **params)
        self.calls.append(("DeleteObject", params["Key"]))
        self.objects.pop(params["Key"], None)

    def get_paginator(self, operation):
        fake = self

        class _Paginator:
            def paginate(self_inner, Bucket, Prefix="", Delimiter=None):
                # As S3 answers: up to 1000 keys and folders a page, in key order, each page asked for when reached.
                entries: list = []
                for key in sorted(k for k in fake.objects if k.startswith(Prefix)):
                    rest = key[len(Prefix) :]
                    if Delimiter and Delimiter in rest:
                        folder = Prefix + rest.split(Delimiter)[0] + Delimiter
                        entries += [] if ("folder", folder) in entries else [("folder", folder)]
                    else:
                        entries.append(("key", key))
                for start in range(0, max(len(entries), 1), 1000):
                    fake.reads.append(("ListObjectsV2", Prefix))
                    page = entries[start : start + 1000]
                    folders = [{"Prefix": name} for kind, name in page if kind == "folder"]
                    yield {
                        "Contents": [
                            {"Key": key, "Size": len(fake.objects[key]), "ETag": fake._etag(key)}
                            for kind, key in page
                            if kind == "key"
                        ],
                        **({"CommonPrefixes": folders} if folders else {}),
                    }

        return _Paginator()

    def get_object(self, **params):
        _checked("GetObject", **params)
        key, ranged = params["Key"], "Range" in params
        first, last = map(int, params["Range"].removeprefix("bytes=").split("-")) if ranged else (0, None)
        self.reads.append(("GetObject", key, (first, last - first + 1) if ranged else None))
        if key not in self.objects:
            raise _s3_error(404, "NoSuchKey")
        if "IfMatch" in params and params["IfMatch"] != self._etag(key):
            raise _s3_error(412, "PreconditionFailed")
        payload = self.objects[key]
        if ranged:
            if first >= len(payload):
                raise _s3_error(416, "InvalidRange")
            payload = payload[first : last + 1]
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

            def read(self_inner):
                return payload

            def close(self_inner):
                closed.append(key)

        return {"ContentLength": len(payload), "Body": _Body()}


def test_s3_fetch_single_object_yields_its_path_below_the_layout_folders(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {"p/e/sub/report.txt": b"hello"}

    out = [
        (n, sz, b"".join(ch)) for n, sz, ch in _backend(monkeypatch, client).fetch(S3Locator(key="p/e/sub/report.txt"))
    ]

    assert out == [("sub/report.txt", 5, b"hello")]
    assert client.closed == ["p/e/sub/report.txt"]  # the GET response is released once its chunks are read


@pytest.mark.parametrize(
    "layout, key, name",
    [
        ("{project_id}/{entity_id}/{path}", "p/e/a/x", "a/x"),
        ("{project_id}/{entity_id}/{path}", "p/e/x", "x"),
        ("{entity_id}/{path}", "e/a/b/x", "a/b/x"),
        ("{project_id}/{entity_id}/{path}", "ingest/x", "ingest/x"),  # not of the layout's shape: the whole key
        (None, "institute/archive/x", "institute/archive/x"),
    ],
)
def test_s3_object_member_name(monkeypatch, layout, key, name):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {key: b"x"}

    [(member, _size, _chunks)] = _backend(monkeypatch, client, layout=layout).fetch(S3Locator(key=key))

    assert member == name


def test_s3_object_chunks_closed_before_the_first_chunk_release_the_get(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {"k.bin": b"hello"}

    [(_name, _size, chunks)] = _backend(monkeypatch, client).fetch(S3Locator(key="k.bin"))
    chunks.close()  # a download client that left before the first byte

    assert client.closed == ["k.bin"]


class _UnreadS3(_FakeS3):
    """Lists and heads objects; reading one fails the test."""

    def get_object(self, Bucket, Key):
        raise AssertionError(f"{Key} was read")


def test_s3_list_files_of_a_folder_gives_each_object_with_its_size_and_reads_none(monkeypatch):
    pytest.importorskip("boto3")

    client = _UnreadS3()
    client.objects = {"p/e/a.json": b"{}", "p/e/sub/": b"", "p/e/sub/b.bin": b"BBB", "p/other/c": b"c"}

    files = _backend(monkeypatch, client).list_files(S3Locator(key="p/e/", is_prefix=True))

    assert files == [("a.json", 2), ("sub/b.bin", 3)]


def test_s3_list_files_of_an_object_gives_its_path_below_the_layout_folders_and_its_size(monkeypatch):
    pytest.importorskip("boto3")

    client = _UnreadS3()
    client.objects = {"p/e/sub/report.txt": b"hello"}

    assert _backend(monkeypatch, client).list_files(S3Locator(key="p/e/sub/report.txt")) == [("sub/report.txt", 5)]


def test_s3_list_files_of_a_missing_object_is_404(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    with pytest.raises(StorageError) as excinfo:
        _backend(monkeypatch, _FakeS3()).list_files(S3Locator(key="p/e/gone.txt"))
    assert excinfo.value.status_code == 404


# Legal in object keys and archive member names alike (see test_download_keeps_legitimate_member_names).
_LEGITIMATE_NAMES = ["a/b/c.bin", "a..b/..c", "back\\slash", "with space.dcm", "report:final.txt", "bericht-ü.txt"]


@pytest.mark.parametrize("is_prefix", [True, False], ids=["folder", "object"])
def test_s3_open_file_opens_every_file_list_files_gives(monkeypatch, is_prefix):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {f"p/e/{name}": name.encode() for name in _LEGITIMATE_NAMES}
    backend = _backend(monkeypatch, client)
    locators = [S3Locator(key="p/e/", is_prefix=True)] if is_prefix else [S3Locator(key=k) for k in client.objects]

    opened = {}
    for locator in locators:
        for path, size in backend.list_files(locator):
            opened_size, chunks = backend.open_file(locator, path)
            opened[path] = (opened_size, size, b"".join(chunks))

    assert opened == {name: (len(name.encode()), len(name.encode()), name.encode()) for name in _LEGITIMATE_NAMES}


@pytest.mark.parametrize(
    "locator, path",
    [
        (S3Locator(key="p/e/", is_prefix=True), "missing.txt"),
        (S3Locator(key="p/e/sub/", is_prefix=True), "../a.txt"),  # never resolved to p/e/a.txt
        (S3Locator(key="p/e/a.txt"), "b.txt"),
        (S3Locator(key="p/e/a.txt"), "p/e/b.txt"),
    ],
    ids=["missing", "dot-segments", "other-object", "other-key"],
)
def test_s3_open_file_of_a_file_the_location_does_not_have_is_404(monkeypatch, locator, path):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    client = _FakeS3()
    client.objects = {"p/e/a.txt": b"a", "p/e/b.txt": b"b"}

    with pytest.raises(StorageError) as excinfo:
        _backend(monkeypatch, client).open_file(locator, path)
    assert excinfo.value.status_code == 404


def test_s3_store_folder_preserves_structure_and_returns_one_prefix_location(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    # A file in a sub-directory must keep its relpath.
    locator = _backend(monkeypatch, client).store(
        "models/run-1/", "folder", False, _uploads(("model.bin", b"weights"), ("weights/layer1.bin", b"L1"))
    )

    assert client.objects == {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
    }
    assert locator == S3Locator(key="models/run-1/", is_prefix=True)


def test_s3_store_file_unit_returns_single_object_location(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    locator = _backend(monkeypatch, client).store("single/", "file", False, _uploads(("../a/report.txt", b"hello")))

    assert client.objects == {"single/a/report.txt": b"hello"}
    assert locator == S3Locator(key="single/a/report.txt")


def test_s3_store_file_unit_rejects_multiple_files(monkeypatch):
    pytest.importorskip("boto3")

    with pytest.raises(ValueError, match="exactly one file"):
        _backend(monkeypatch, _FakeS3()).store("p/", "file", False, _uploads(("a", b"1"), ("b", b"2")))


@pytest.mark.parametrize("size", [9, 25], ids=["one-put", "multipart"])
def test_s3_store_marks_immutable_objects(monkeypatch, size):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    backend = _small_parts(monkeypatch, s3, client)
    backend.store("p/", "folder", True, _uploads(("a.bin", b"a" * size)))
    backend.store("p/", "folder", False, _uploads(("b.bin", b"b" * size)))

    assert client.metadata == {"p/a.bin": {"kaapana-immutable": "true"}, "p/b.bin": {}}


def test_s3_store_overwrites_a_mutable_object_and_refuses_an_immutable_one_with_409(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    client = _FakeS3()
    client.objects = {"p/mutable.bin": b"old", "p/immutable.bin": b"kept"}
    client.metadata = {"p/mutable.bin": {}, "p/immutable.bin": {"kaapana-immutable": "true"}}
    backend = _backend(monkeypatch, client)

    backend.store("p/", "folder", False, _uploads(("mutable.bin", b"new")))
    for immutable in (False, True):
        with pytest.raises(StorageError) as excinfo:
            backend.store("p/", "folder", immutable, _uploads(("immutable.bin", b"other")))
        assert (excinfo.value.status_code, excinfo.value.detail) == (409, "Object p/immutable.bin is immutable")

    assert client.objects == {"p/mutable.bin": b"new", "p/immutable.bin": b"kept"}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


@pytest.mark.parametrize("size", [0, 9, 10, 11, 20, 25])
def test_stream_etag_is_the_etag_of_what_put_stream_writes(size):
    """Parts of 10 bytes: a file shorter than one part goes in one PUT, from one part on in a multipart upload."""
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    data = bytes(range(size))
    s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10, {}, {})
    reader = io.BytesIO(data)

    assert s3._stream_etag(reader, 10) == client.head_object(Bucket="proj", Key="p/f.bin")["ETag"]
    assert reader.read() == b""


@pytest.mark.parametrize("size", [9, 10, 25], ids=["one-put", "exactly-one-part", "multipart"])
def test_s3_store_counts_an_immutable_file_sent_again_unchanged_as_written(monkeypatch, size):
    """What a repeat of an upload that failed after writing the file sends, e.g. when its location was not recorded."""
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    backend = _small_parts(monkeypatch, s3, client)
    data = bytes(range(size))
    backend.store("p/", "file", True, _uploads(("k.bin", data)))
    written = len(client.calls)
    reader = io.BytesIO(data)

    assert backend.store("p/", "file", True, [("k.bin", reader)]) == S3Locator(key="p/k.bin")
    assert client.calls[written:] == []
    assert reader.read() == b""  # read to its end: the next file's bytes follow it in the request
    assert (client.objects, client.metadata) == ({"p/k.bin": data}, {"p/k.bin": {"kaapana-immutable": "true"}})


@pytest.mark.parametrize("size", [9, 25], ids=["one-put", "multipart"])
@pytest.mark.parametrize("again", ["other-bytes", "same-bytes-mutable"])
def test_s3_store_refuses_an_immutable_file_sent_again_changed_with_409(monkeypatch, size, again):
    pytest.importorskip("boto3")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    client = _FakeS3()
    backend = _small_parts(monkeypatch, s3, client)
    data = bytes(range(size))
    backend.store("p/", "file", True, _uploads(("k.bin", data)))
    written = len(client.calls)

    with pytest.raises(StorageError) as excinfo:
        if again == "other-bytes":
            backend.store("p/", "file", True, _uploads(("k.bin", data[::-1])))
        else:
            backend.store("p/", "file", False, _uploads(("k.bin", data)))

    assert (excinfo.value.status_code, excinfo.value.detail) == (409, "Object p/k.bin is immutable")
    assert client.calls[written:] == []
    assert client.objects == {"p/k.bin": data}


def test_s3_store_repeat_completes_a_folder_whose_immutable_files_an_earlier_attempt_wrote(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    client = _FakeS3()
    backend = _small_parts(monkeypatch, s3, client)
    files = [("s.bin", b"s" * 7), ("a.bin", b"a" * 25), ("b.bin", b"b" * 25)]
    with pytest.raises(RuntimeError, match="client went away"):
        backend.store("p/", "folder", True, iter(_uploads(*files[:2]) + [("b.bin", _FailingReader(after=0))]))
    written = len(client.calls)

    assert backend.store("p/", "folder", True, iter(_uploads(*files))) == S3Locator(key="p/", is_prefix=True)
    assert client.calls[written:] == [("CreateMultipartUpload", "p/b.bin"), ("CompleteMultipartUpload", "p/b.bin")]
    assert client.objects == {f"p/{name}": data for name, data in files}


@pytest.mark.parametrize("status, expected", [(403, 403), (500, 502)])
def test_s3_store_writes_nothing_when_it_cannot_tell_whether_an_object_is_immutable(monkeypatch, status, expected):
    """Only a 404 means there is no object; a failed HEAD must not read as one."""
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    client = _FakeS3()
    monkeypatch.setattr(client, "head_object", lambda **params: _raise(status))

    with pytest.raises(StorageError) as excinfo:
        _backend(monkeypatch, client).store("p/", "folder", False, _uploads(("f.bin", b"x")))

    assert excinfo.value.status_code == expected
    assert client.calls == []


@pytest.mark.parametrize("region, constraint", [("us-east-1", None), ("eu-central-1", "eu-central-1")])
def test_s3_create_bucket_creates_it_once_in_the_store_region(monkeypatch, region, constraint):
    pytest.importorskip("boto3")

    client = _FakeS3()
    created: list = []
    create = client.create_bucket
    monkeypatch.setattr(client, "create_bucket", lambda **params: created.append(params) or create(**params))
    backend = _backend(monkeypatch, client, region=region)

    backend.create_bucket()
    backend.create_bucket()  # another worker process, or a restart

    assert client.buckets == {"kaapana-data"}
    expected = {"Bucket": "kaapana-data"}
    if constraint:
        expected["CreateBucketConfiguration"] = {"LocationConstraint": constraint}
    assert created == [expected, expected]


@pytest.mark.parametrize("code, ok", [("BucketAlreadyExists", True), ("AccessDenied", False)])
def test_s3_create_bucket_fails_only_when_the_bucket_cannot_be_had(monkeypatch, code, ok):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    client = _FakeS3()

    def refuse(**params):
        raise _s3_error(409 if ok else 403, code)

    monkeypatch.setattr(client, "create_bucket", refuse)
    backend = _backend(monkeypatch, client)

    if ok:
        backend.create_bucket()
    else:
        with pytest.raises(StorageError) as excinfo:
            backend.create_bucket()
        assert excinfo.value.status_code == 403


def test_create_buckets_only_for_s3_stores_that_take_uploads(monkeypatch):
    pytest.importorskip("boto3")
    from app.registry import StoreRegistry
    from app.services.backends import build_stores, create_buckets, s3
    from conftest import DCM4CHEE

    client = _FakeS3()
    monkeypatch.setattr(s3, "_s3_client", lambda config: client)
    registry = {
        "default_upload_store": "minio",
        "stores": [MINIO, {**MINIO, "id": "archive", "bucket": "archive", "layout": None}, DCM4CHEE],
    }

    create_buckets(build_stores(StoreRegistry.model_validate(registry)))

    assert client.calls == [("CreateBucket", "kaapana-data")]


def test_startup_creates_the_buckets(monkeypatch, stores, s3):
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setattr("app.main.get_stores", lambda: stores)
    with TestClient(app):
        pass

    assert s3.calls == [("CreateBucket", "kaapana-data")]


def _s3_error(status: int, code: str):
    """Build the ``ClientError`` botocore raises for an S3 error answer."""
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": code, "Message": f"{code}."}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )


class _NoObjects:
    def head_object(self, **params):
        raise _s3_error(404, "404")


def test_s3_store_translates_access_denied_to_storage_error(monkeypatch):
    """The bug: an S3 AccessDenied used to escape store() and
    surface as a 500. It must now become a StorageError carrying the 403."""
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    class _DenyingS3(_NoObjects):
        def put_object(self, **params):
            raise _s3_error(403, "AccessDenied")

    with pytest.raises(StorageError) as excinfo:
        _backend(monkeypatch, _DenyingS3()).store("p/", "file", False, _uploads(("f.bin", b"x")))
    assert excinfo.value.status_code == 403


@pytest.mark.parametrize("error", ["5xx", "unreachable", "read-timeout", "dropped-connection"])
def test_s3_store_maps_upstream_failure_to_502(monkeypatch, error):
    pytest.importorskip("boto3")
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

    class _FailingS3(_NoObjects):
        def put_object(self, **params):
            raise raised

    with pytest.raises(StorageError) as excinfo:
        _backend(monkeypatch, _FailingS3()).store("p/", "file", False, _uploads(("f.bin", b"x")))
    assert excinfo.value.status_code == 502


@contextmanager
def _store_server(answer):
    """S3 requests to ``answer(method, path, headers) -> (status, body)``; yields the endpoint and the requests."""
    seen: list = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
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


def _server_backend(endpoint, bucket="proj", **overrides):
    """A backend with a real boto3 client for the store at ``endpoint``."""
    from app.services.backends import s3

    store = {"connect_timeout": 2, "read_timeout": 2, **overrides}
    return s3.S3Backend(_store(endpoint_url=f"http://{endpoint}", bucket=bucket, **store))


def _absent_then(status, body=b""):
    """No object at any key (HEAD 404), and ``status``/``body`` for every other request."""
    return lambda method, path, headers: (404, b"") if method == "HEAD" else (status, body)


@pytest.mark.usefixtures("no_proxy")
@pytest.mark.parametrize("immutable", [False, True])
def test_s3_requests_are_path_style_sigv4_without_sdk_checksums(monkeypatch, immutable):
    pytest.importorskip("boto3")

    with _store_server(_absent_then(200)) as (endpoint, seen):
        _server_backend(endpoint).store("p/", "file", immutable, _uploads(("f.bin", b"data")))

    head, put = seen
    assert (head["method"], head["path"]) == ("HEAD", "/proj/p/f.bin")
    assert (put["method"], put["path"], put["body"]) == ("PUT", "/proj/p/f.bin", b"data")
    headers = {k.lower(): v for k, v in put["headers"].items()}
    assert "x-amz-security-token" not in headers
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=access-key-7f3a/")
    assert "/us-east-1/s3/aws4_request" in headers["authorization"]
    # A stricter S3-compatible store may refuse the SDK's optional checksum headers or aws-chunked bodies.
    assert not [k for k in headers if k.startswith("x-amz-checksum") or k == "x-amz-sdk-checksum-algorithm"]
    assert "content-encoding" not in headers
    assert headers.get("x-amz-meta-kaapana-immutable") == ("true" if immutable else None)
    assert headers["if-none-match"] == "*"  # the check found no object


@pytest.mark.usefixtures("no_proxy")
def test_s3_credentials_stay_out_of_debug_logs(monkeypatch, caplog):
    pytest.importorskip("boto3")

    # Logging reconfigured after the backend was imported, as an operator debugging the store might do.
    for name in (None, "botocore", "botocore.endpoint", "botocore.auth", "urllib3"):
        caplog.set_level(logging.DEBUG, logger=name)
    with _store_server(_absent_then(200)) as (endpoint, seen):
        backend = _server_backend(endpoint)
        backend.store("p/", "file", False, _uploads(("f.bin", b"data")))
        list(backend.fetch(S3Locator(key="p/f.bin")))

    assert seen and any(r.name.startswith("botocore") and r.levelno == logging.DEBUG for r in caplog.records)
    for secret in ("secret-key-7f3a", "access-key-7f3a"):
        assert secret not in caplog.text


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_answer_echoing_the_signed_request_stays_out_of_debug_logs(monkeypatch, caplog):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    def signature_does_not_match(method, path, headers):
        # An AWS-style answer echoes the access key id and the canonical request.
        canonical = f"{method}\n{path}\n\nauthorization:{headers['authorization']}\n"
        return 403, (
            "<Error><Code>SignatureDoesNotMatch</Code><Message>The request signature does not match.</Message>"
            f"<AWSAccessKeyId>access-key-7f3a</AWSAccessKeyId><CanonicalRequest>{canonical}</CanonicalRequest></Error>"
        ).encode()

    for name in (None, "botocore", "botocore.parsers"):
        caplog.set_level(logging.DEBUG, logger=name)
    with _store_server(signature_does_not_match) as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            list(_server_backend(endpoint).fetch(S3Locator(key="p/f.bin")))

    assert (excinfo.value.status_code, excinfo.value.detail) == (403, "The request signature does not match.")
    assert seen and any(r.name.startswith("botocore") and r.levelno == logging.DEBUG for r in caplog.records)
    assert "access-key-7f3a" not in caplog.text


# Plain names botocore 1.44.5 still sends to another host (S3 Express; an Outposts alias goes to AWS over https).
_REROUTED_BUCKETS = ["mybucket--usw2-az1--x-s3", "mybucket--use1-az4--xa-s3", "o" + "x" * 42 + "--op-s3"]
# A plain name its endpoint rules cannot place at all: an Outposts alias with an unknown hardware type.
_UNPLACEABLE_BUCKET = "o" + "x" * 55 + "--op-s3"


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
    from app.services.backends.base import StorageError

    sent: list = []
    monkeypatch.setattr("botocore.httpsession.URLLib3Session.send", lambda self, request: sent.append(request.url))
    # A host name, as the store has in the cluster: for an IP botocore keeps path style by itself.
    backend = _server_backend("localhost:9", bucket=bucket)
    with pytest.raises(StorageError) as excinfo:
        if call == "upload":
            backend.store("p/", "folder", False, [("f", io.BytesIO(b"x"))])
        else:
            list(backend.fetch(S3Locator(key="p/f.bin", is_prefix=call == "download-by-prefix")))

    assert excinfo.value.status_code == 400 and excinfo.value.detail.startswith(detail)
    assert sent == []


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
    "CreateBucket": lambda c: c.create_bucket(Bucket="proj"),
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
        client = s3._s3_client(_store(endpoint_url=f"http://{endpoint}", max_attempts=1))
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


@pytest.mark.usefixtures("no_proxy")
def test_s3_rejection_keeps_its_status_and_message(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    denied = b"<Error><Code>AccessDenied</Code><Message>Access Denied.</Message></Error>"
    with _store_server(_absent_then(403, denied)) as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            _server_backend(endpoint).store("p/", "file", False, _uploads(("f", b"x")))

    assert (excinfo.value.status_code, excinfo.value.detail) == (403, "Access Denied.")
    assert [r["method"] for r in seen] == ["HEAD", "PUT"]  # a 4xx is not retried


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_failure_is_retried_up_to_the_attempts_then_502(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    failed = b"<Error><Code>InternalError</Code><Message>boom</Message></Error>"
    with _store_server(lambda method, path, headers: (500, failed)) as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            list(_server_backend(endpoint, max_attempts=2).fetch(S3Locator(key="p/f.bin")))

    assert excinfo.value.status_code == 502
    assert len(seen) == 2


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_that_does_not_answer_is_502_after_the_attempts(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    released = threading.Event()

    def stalled(method, path, headers):
        released.wait(3)
        return 200, b"late"

    with _store_server(stalled) as (endpoint, seen):
        backend = _server_backend(endpoint, read_timeout=0.3, max_attempts=2)
        started = time.monotonic()
        with pytest.raises(StorageError) as excinfo:
            list(backend.fetch(S3Locator(key="p/f.bin")))
        elapsed = time.monotonic() - started
        released.set()

    assert excinfo.value.status_code == 502
    assert len(seen) == 2
    assert elapsed < 2


@pytest.mark.usefixtures("no_proxy")
def test_s3_store_failing_write_leaves_no_object_and_sends_no_delete(monkeypatch):
    pytest.importorskip("boto3")
    from app.services.backends.base import StorageError

    failed = b"<Error><Code>InternalError</Code><Message>boom</Message></Error>"
    with _store_server(_absent_then(500, failed)) as (endpoint, seen):
        with pytest.raises(StorageError) as excinfo:
            _server_backend(endpoint, max_attempts=1).store("p/", "folder", False, _uploads(("f", b"x")))

    assert excinfo.value.status_code == 502
    assert [r["method"] for r in seen] == ["HEAD", "PUT"]


@pytest.mark.usefixtures("no_proxy")
def test_s3_fetch_follows_listing_pages_and_streams_each_object(monkeypatch):
    pytest.importorskip("boto3")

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
        backend = _server_backend(endpoint)
        out = {n: (sz, b"".join(ch)) for n, sz, ch in backend.fetch(S3Locator(key="p", is_prefix=True))}

    assert out == {"a.bin": (3, b"AAA"), "sub/b.bin": (3 << 20, b"B" * (3 << 20))}
    assert [r["path"].split("?")[0] for r in seen] == ["/proj", "/proj/p/a.bin", "/proj", "/proj/p/sub/b.bin"]


def test_s3_fetch_prefix_yields_structure_preserving_relpaths(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
        "models/run-1/sub/": b"",  # directory marker -> skipped
    }

    locator = S3Locator(key="models/run-1/", is_prefix=True)
    out = {n: (sz, b"".join(ch)) for n, sz, ch in _backend(monkeypatch, client).fetch(locator)}

    assert out == {"model.bin": (7, b"weights"), "weights/layer1.bin": (2, b"L1")}


def test_folder_location_materialises_nested_structure_under_entity(monkeypatch, tmp_path):
    """End-to-end wiring: a folder location's nested objects survive the
    fetch -> entity-prefixed arcname -> stream_tar -> extract round-trip.

    Unlike PACS (flat instance names), an S3 folder yields sub-directory relpaths;
    this asserts the nested dirs land under ``<entity_id>/`` on extraction.
    """
    import tarfile

    pytest.importorskip("boto3")

    from app.services.archive import stream_tar

    client = _FakeS3()
    client.objects = {
        "models/run-1/model.bin": b"weights",
        "models/run-1/weights/layer1.bin": b"L1",
    }

    locator = S3Locator(key="models/run-1/", is_prefix=True)
    # Mirror api/v1._iter_files: prefix each relpath with the entity id.
    files = ((f"e1/{relpath}", size, chunks) for relpath, size, chunks in _backend(monkeypatch, client).fetch(locator))
    archive = b"".join(stream_tar(files))

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        tar.extractall(path=tmp_path, filter="data")

    assert (tmp_path / "e1" / "model.bin").read_bytes() == b"weights"
    assert (tmp_path / "e1" / "weights" / "layer1.bin").read_bytes() == b"L1"


@pytest.mark.parametrize("cap, part_size", [(10 * 1024**3, 8 << 20), (100 * 1024**3, 10737419)])
def test_s3_store_part_size_follows_the_upload_cap(monkeypatch, cap, part_size):
    pytest.importorskip("boto3")
    from app.services.backends import s3

    calls = []
    monkeypatch.setattr(
        s3,
        "_put_stream",
        lambda client, bucket, key, reader, size, metadata, condition: calls.append((key, reader, size)),
    )
    settings = Settings(max_upload_bytes=cap)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    reader = io.BytesIO(b"weights")
    _backend(monkeypatch, _FakeS3()).store("p/", "file", False, [("m.bin", reader)])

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
    s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10, {}, {})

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
    worker = threading.Thread(target=s3._put_stream, args=(client, "proj", "p/f.bin", reader, 10, {}, {}))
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
        s3._put_stream(client, "proj", "p/f.bin", reader, 10, {}, {})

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
        s3._put_stream(client, "proj", "p/f.bin", _Endless(fail_after=3), 10, {}, {})

    assert [name for name, _ in client.calls] == ["CreateMultipartUpload", "AbortMultipartUpload"]
    assert client.uploads == {} and client.objects == {}


@pytest.mark.parametrize(
    "size, code, status",
    [(9, "PreconditionFailed", 412), (25, "NoSuchUpload", 502), (25, "PreconditionFailed", 412)],
    ids=["one-put", "multipart-upload-gone", "multipart-condition-broken"],
)
@pytest.mark.parametrize(
    "landed, other",
    [(True, None), (False, None), (False, b"other"), (False, "same bytes, other metadata")],
    ids=["went-through", "gone", "other-object", "other-metadata"],
)
def test_put_stream_write_repeated_after_a_lost_reply(monkeypatch, size, code, status, landed, other):
    """The SDK's repeat of a write that went through finds the upload gone, or under a condition fails it."""
    pytest.importorskip("boto3")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    client = _FakeS3()
    data = bytes(range(size))
    if other:
        client.objects["p/f.bin"] = data if isinstance(other, str) else other
        client.metadata["p/f.bin"] = {}
    operation = "put_object" if size < 10 else "complete_multipart_upload"
    write = getattr(client, operation)

    def reply_lost(**params):
        if landed:
            write(**params)
        raise _s3_error(404 if code == "NoSuchUpload" else 412, code)

    monkeypatch.setattr(client, operation, reply_lost)
    metadata = {"kaapana-immutable": "true"}
    if landed:
        s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10, metadata, {"IfNoneMatch": "*"})
        assert (client.objects, client.metadata) == ({"p/f.bin": data}, {"p/f.bin": metadata})
    else:
        with pytest.raises(StorageError) as excinfo:
            s3._put_stream(client, "proj", "p/f.bin", io.BytesIO(data), 10, metadata, {"IfNoneMatch": "*"})
        assert excinfo.value.status_code == status


@pytest.mark.parametrize("size", [9, 25], ids=["one-put", "multipart"])
@pytest.mark.parametrize("existing", [None, b"mutable"], ids=["new-key", "mutable-object"])
@pytest.mark.parametrize("meanwhile", [b"other upload", "immutable"])
def test_s3_store_refuses_with_409_when_another_upload_wrote_the_key_after_the_check(
    monkeypatch, size, existing, meanwhile
):
    """The write is conditional on what the check saw, so it never replaces what another upload wrote since."""
    pytest.importorskip("boto3")
    from app.services.backends import s3
    from app.services.backends.base import StorageError

    client = _FakeS3()
    if existing:
        client.objects["p/k.bin"] = existing
    backend = _small_parts(monkeypatch, s3, client)

    class _OtherUploadMeanwhile:
        """The file's bytes, read only after another upload has written the key."""

        def __init__(self):
            self.data = io.BytesIO(b"x" * size)
            self.wrote = False

        def read(self, n=-1):
            if not self.wrote:
                self.wrote = True
                client.objects["p/k.bin"] = b"other upload" if meanwhile != "immutable" else b"immutable"
                client.metadata["p/k.bin"] = {"kaapana-immutable": "true"} if meanwhile == "immutable" else {}
            return self.data.read(n)

    with pytest.raises(StorageError) as excinfo:
        backend.store("p/", "folder", False, [("k.bin", _OtherUploadMeanwhile())])

    assert (excinfo.value.status_code, excinfo.value.detail) == (
        409,
        "Object p/k.bin was changed by another upload meanwhile",
    )
    assert client.objects == {"p/k.bin": b"other upload" if meanwhile != "immutable" else b"immutable"}
    assert client.uploads == {}  # an unfinished multipart upload is aborted


def test_s3_store_writes_on_condition_of_what_it_checked(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    client.objects = {"p/old.bin": b"old"}
    put = client.put_object
    conditions: list = []
    monkeypatch.setattr(
        client,
        "put_object",
        lambda **params: conditions.append({k: v for k, v in params.items() if k.startswith("If")}) or put(**params),
    )

    _backend(monkeypatch, client).store("p/", "folder", False, _uploads(("old.bin", b"new"), ("new.bin", b"n")))

    assert conditions == [{"IfMatch": f'"{hashlib.md5(b"old").hexdigest()}"'}, {"IfNoneMatch": "*"}]
    assert client.objects == {"p/old.bin": b"new", "p/new.bin": b"n"}


def _small_parts(monkeypatch, s3, client):
    """A backend on ``client`` with parts of 10 bytes, so a test body of a few dozen bytes goes multipart."""
    monkeypatch.setattr(s3, "_MIN_PART_SIZE", 10)
    settings = Settings(max_upload_bytes=1000)
    monkeypatch.setattr(s3, "get_settings", lambda: settings)
    return _backend(monkeypatch, client)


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
    from app.services.backends import s3

    client = _FakeS3()
    client.objects = {"p/old.bin": b"earlier attempt"}
    backend = _small_parts(monkeypatch, s3, client)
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
        backend.store("p/", "folder", False, iter(files))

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
    from app.services.backends.base import StorageError

    backend = _backend(monkeypatch, client := _FakeS3())
    a_bytes, b_bytes = (b"same", b"same") if same_bytes else (b"A", b"B")

    def a_uploads():  # upload A writes k.txt and gets its answer
        backend.store("p/", "folder", False, _uploads(("k.txt", a_bytes)))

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
    # B fails either way: its client leaves, or A wrote other bytes to k.txt after B checked it and B's write of it
    # is refused (the same bytes count as B's own write).
    refused = order == "a-writes-k-first" and not same_bytes
    failure = (StorageError, "changed") if refused else (RuntimeError, "client went away")
    with pytest.raises(failure[0], match=failure[1]):
        backend.store("p/", "folder", False, iter(files))

    # Nothing is deleted, and k.txt holds A's write, the one that succeeded.
    assert client.objects == {"p/k.txt": a_bytes}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]


def test_s3_store_file_unit_keeps_the_first_object_when_a_second_arrives(monkeypatch):
    pytest.importorskip("boto3")

    client = _FakeS3()
    with pytest.raises(ValueError, match="exactly one file"):
        _backend(monkeypatch, client).store("p/", "file", False, iter(_uploads(("a", b"1"), ("b", b"2"))))

    assert client.objects == {"p/a": b"1"}
    assert not [call for call in client.calls if call[0] == "DeleteObject"]
