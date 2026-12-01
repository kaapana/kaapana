"""The DICOM reads of a series stored as Part-10 files in an S3 store's folder, as only that store type does them: the
naming rule, the store calls, the version pin, bounded header reads, what the file reader refuses, and Accept as stored.
The contract both store types keep is in ``test_dicom_endpoints.py``."""

import io
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from app.models import S3Locator
from app.services.backends import s3 as s3_backend
from app.services.backends.base import StorageError
from app.services.file_dicom_reader import FileDicomReader
from pydicom import Dataset, dcmread
from pydicom.encaps import encapsulate
from pydicom.uid import ExplicitVRLittleEndian, JPEGBaseline8Bit, JPEGLosslessSV1
from requests_toolbelt.multipart.decoder import MultipartDecoder
from test_backends import (
    _backend,
    _FakeS3,
    _s3_error,
    _server_backend,
    _store_server,
    no_proxy,  # noqa: F401 - a fixture
)
from test_dicom_endpoints import _BULK, _BULK_VALUE, _FILES, _PIXELS, _SOP, _instance, _read
from test_location_endpoints import _located

_FOLDER = S3Locator(key="p/e/", is_prefix=True)
_LIST = ("ListObjectsV2", "p/e/")


@pytest.fixture
def folder(stores, data_api, s3, locations):
    """The fake client of the S3 store, whose folder ``p/e/`` is the only location of ``ENTITY``; the tests against a
    stub store keep boto3's own client."""
    _located(locations)
    return s3


def _key(sop_uid: str) -> str:
    return f"p/e/{sop_uid}.dcm"


def _parts(resp) -> list:
    return [part.content for part in MultipartDecoder(resp.content, resp.headers["content-type"]).parts]


def test_only_objects_directly_in_the_folder_named_by_a_sop_instance_uid_are_instances(folder):
    named_otherwise = ["1.2.3.6.DCM", "1.2.3.6.dcm.bak", "1.2.3.6", "sub/1.2.3.6.dcm", "x1.2.3.6.dcm", "1..2.dcm"]
    folder.objects = {
        _key(_SOP): _FILES[_SOP],
        "p/e/notes.txt": b"notes",
        f"p/e/1.{'2' * 63}.dcm": _instance("1.2.3.6"),  # 65 characters: no SOPInstanceUID
        **{f"p/e/{name}": _instance("1.2.3.6") for name in named_otherwise},
    }

    listed, series = _read("instances"), _read("")

    assert [entry["00080018"]["Value"] for entry in listed.json()] == [[_SOP]]
    assert _parts(series) == [_FILES[_SOP]]
    assert {read[1] for read in folder.reads if read != _LIST} == {_key(_SOP)}
    assert _read("instances/1.2.3.6/metadata").status_code == 404


_MANY = {f"1.2.3.{n}": _instance(f"1.2.3.{n}") for n in range(10, 15)}
_ONE = "1.2.3.10"


def _header(sop_uid: str) -> tuple:
    return "GetObject", _key(sop_uid), (128, len(_MANY[sop_uid]) - 128)  # a short header: one read of all after it


def _whole(sop_uid: str) -> tuple:
    return "GetObject", _key(sop_uid), (0, len(_MANY[sop_uid]))


_HEAD = ("HeadObject", _key(_ONE))


@pytest.mark.parametrize(
    "read, calls",
    [
        ("instances", [_LIST, *map(_header, _MANY)]),
        ("metadata", [_LIST, *map(_header, _MANY)]),
        (f"instances/{_ONE}/metadata", [_HEAD, _header(_ONE)]),
        (f"instances/{_ONE}/frames/2", [_HEAD, _header(_ONE), ("GetObject", _key(_ONE), (len(_MANY[_ONE]) - 32, 16))]),
        (
            f"instances/{_ONE}/bulkdata/{_BULK}",
            [_HEAD, _header(_ONE), ("GetObject", _key(_ONE), (_MANY[_ONE].index(_BULK_VALUE), 2048))],
        ),
        (f"instances/{_ONE}", [_HEAD, _header(_ONE), _whole(_ONE)]),
        ("", [_LIST, *map(_whole, _MANY)]),
    ],
    ids=["instances", "metadata", "instance-metadata", "frame", "bulkdata", "instance", "series"],
)
def test_the_store_calls_of_each_read(folder, read, calls):
    folder.objects = {_key(sop_uid): data for sop_uid, data in _MANY.items()}

    assert _read(read).status_code == 200

    # The listing or HEAD that finds the series or instance serves the read too; headers are read concurrently.
    assert sorted(folder.reads) == sorted(calls)
    whole = [call for call in folder.reads if call[0] == "GetObject" and call[2] == (0, len(folder.objects[call[1]]))]
    assert bool(whole) == (read in ("", f"instances/{_ONE}"))


def test_a_rendered_instance_is_501_without_a_store_call_beyond_the_lookup_and_logs_no_failure(folder, caplog):
    folder.objects = {_key(sop_uid): data for sop_uid, data in _MANY.items()}

    resp = _read(f"instances/{_ONE}/rendered", headers={"Accept": "image/png"})

    assert (resp.status_code, resp.json()) == (
        501,
        {"detail": "Rendering is not available for a series stored as files"},
    )
    assert folder.reads == [_HEAD]  # the HEAD that finds the instance, as for every instance read
    assert "Store request failed" not in caplog.text


def test_headers_are_read_a_bounded_number_at_a_time_and_answered_in_listing_order(folder, monkeypatch):
    many = {f"1.2.3.{n}": _instance(f"1.2.3.{n}") for n in range(10, 30)}
    folder.objects = {_key(sop_uid): data for sop_uid, data in many.items()}
    get, lock, in_flight = folder.get_object, threading.Lock(), [0, 0]  # now, most

    def slow_get(**params):
        with lock:
            in_flight[0] += 1
            in_flight[1] = max(in_flight)
        time.sleep(0.002 * (40 - int(params["Key"][-6:-4])))  # earlier objects take longer: answers come out of order
        try:
            return get(**params)
        finally:
            with lock:
                in_flight[0] -= 1

    monkeypatch.setattr(folder, "get_object", slow_get)

    resp = _read("instances")

    assert [entry["00080018"]["Value"][0] for entry in resp.json()] == sorted(many)
    assert in_flight[1] == s3_backend._PARALLEL_READS


_READS_OF_HEADERS = [
    "instances",
    "metadata",
    f"instances/{_SOP}/metadata",
    f"instances/{_SOP}/frames/1",
    f"instances/{_SOP}/bulkdata/{_BULK}",
    f"instances/{_SOP}",
]


@pytest.mark.parametrize("change", ["replaced", "removed"])
@pytest.mark.parametrize("read", _READS_OF_HEADERS)
def test_an_object_changed_after_it_was_found_is_409_without_reading_its_new_bytes(folder, monkeypatch, read, change):
    folder.objects = {_key(_SOP): _FILES[_SOP]}
    get = folder.get_object

    def changed_first(**params):
        if change == "replaced":
            folder.objects[params["Key"]] = _FILES["1.2.3.5"]
        else:
            folder.objects.pop(params["Key"], None)
        return get(**params)

    monkeypatch.setattr(folder, "get_object", changed_first)

    resp = _read(read)

    assert (resp.status_code, resp.json()) == (409, {"detail": f"Instance {_SOP} changed while it was read"})


def test_an_object_replaced_while_it_is_sent_ends_the_answer_with_an_error_not_with_its_new_bytes(stores, folder):
    folder.objects = {_key(sop_uid): data for sop_uid, data in _FILES.items()}
    backend = FileDicomReader(stores.backends["minio"])
    _, chunks = backend.retrieve_series(backend.series(_FOLDER), None)
    assert next(chunks).startswith(b"--")  # the first part's header, before any read
    folder.objects[_key(_SOP)] = _FILES["1.2.3.5"]

    with pytest.raises(StorageError) as excinfo:
        list(chunks)

    assert (excinfo.value.status_code, excinfo.value.detail) == (409, f"Instance {_SOP} changed while it was read")


@pytest.mark.parametrize(
    "status, code, mapped",
    [(404, "NoSuchKey", 409), (412, "PreconditionFailed", 409), (416, "InvalidRange", 409), (403, "AccessDenied", 403)],
)
def test_a_ranged_read_the_store_refuses_is_409_if_the_object_changed_else_as_any_store_failure(status, code, mapped):
    class _Refusing:
        def get_object(self, **params):
            raise _s3_error(status, code)

    with pytest.raises(StorageError) as excinfo:
        s3_backend._ObjectSource(_Refusing(), "kaapana-data", _key(_SOP), 1000, '"e"', _SOP).read(0, 10)

    assert excinfo.value.status_code == mapped


def test_a_read_of_no_bytes_asks_the_store_nothing():
    assert s3_backend._ObjectSource(None, "kaapana-data", _key(_SOP), 1000, '"e"', _SOP).read(1000, 0) == b""


@pytest.mark.parametrize(
    "stored",
    [
        b"no DICOM file at all" * 10,
        _FILES[_SOP][:-100],  # in the bulk data element
        _FILES[_SOP].replace(ExplicitVRLittleEndian.encode() + b"\0", b"1.2.840.10008.1.2.2\0"),
        _FILES["1.2.3.5"],
    ],
    ids=["no-dicom", "cut-off", "big-endian", "another-instance"],
)
@pytest.mark.parametrize("read", _READS_OF_HEADERS)
def test_a_stored_file_the_reader_cannot_serve_is_422_naming_the_instance_and_no_key(folder, read, stored):
    folder.objects = {_key(_SOP): stored}

    resp = _read(read)

    assert resp.status_code == 422  # not a 5xx: a client repeating it gets the same answer
    detail = resp.json()["detail"]
    assert detail.startswith(f"Instance {_SOP}: ")
    assert not any(secret in detail for secret in ("p/e/", "kaapana-data", "minio", "access-key", "secret-key"))


@pytest.mark.parametrize(
    "read, detail",
    [
        (f"instances/{_SOP}/frames/4", "The instance has no frame 4"),
        (f"instances/{_SOP}/frames/1,4", "The instance has no frame 4"),
        (f"instances/{_SOP}/bulkdata/00091011", "The instance has no bulk data at 00091011"),
    ],
)
def test_what_an_instance_does_not_have_is_404(folder, read, detail):
    folder.objects = {_key(_SOP): _FILES[_SOP]}

    resp = _read(read)

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Instance {_SOP}: {detail}"})


def test_a_series_behind_a_full_first_page_of_the_listing_is_found(folder):
    folder.objects = {_key(_SOP): _FILES[_SOP], **{f"p/e/0-{n:04}/x": b"x" for n in range(1000)}}  # sorting first

    listed, missing = _read("instances"), _read("instances/1.2.3.9/metadata")

    assert [entry["00080018"]["Value"] for entry in listed.json()] == [[_SOP]]
    assert (missing.status_code, missing.json()) == (404, {"detail": "No instance 1.2.3.9 in the series"})
    assert folder.reads.count(_LIST) == 4  # two pages each


def test_a_large_header_is_answered_503_while_another_is_read(folder, monkeypatch):
    from app.services import dicom_file

    monkeypatch.setattr(dicom_file, "_LARGE_HEADER", 10)
    monkeypatch.setattr(dicom_file, "LARGE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(dicom_file, "_LARGE_PARSES", threading.BoundedSemaphore(1))
    folder.objects = {_key(_SOP): _FILES[_SOP]}
    dicom_file._LARGE_PARSES.acquire()  # another worker thread reading a large header

    resp = _read(f"instances/{_SOP}/metadata")

    assert (resp.status_code, resp.headers["retry-after"]) == (503, "0.05")
    assert resp.json() == {"detail": "Another header of more than 10 elements is being read"}
    dicom_file._LARGE_PARSES.release()
    assert _read(f"instances/{_SOP}/metadata").status_code == 200


def test_the_metadata_of_a_header_with_a_number_json_cannot_hold_leaves_its_value_out(folder):
    ds = dcmread(io.BytesIO(_FILES[_SOP]))
    ds.add_new(0x00189087, "FD", float("nan"))  # Diffusion b-value
    buffer = io.BytesIO()
    ds.save_as(buffer, enforce_file_format=True)
    folder.objects = {_key(_SOP): buffer.getvalue(), _key("1.2.3.5"): _FILES["1.2.3.5"]}

    resp = _read("metadata")

    assert resp.status_code == 200
    assert [dataset.get("00189087") for dataset in resp.json()] == [{"vr": "FD"}, None]


_PACS = "http://dcm4chee-service.services.svc:8080/dcm4chee-arc/aets/KAAPANA/rs/studies/9.9/series/9.9.9"
_PREFIX = "/dicomweb-api/studies/1.2/series/1.2.3/"


def _exported_from_a_pacs() -> bytes:
    """The instance with the RetrieveURLs a PACS gave it, at the top and in a sequence item."""
    ds = dcmread(io.BytesIO(_FILES[_SOP]))
    ds.add_new(0x00081190, "UR", f"{_PACS}/instances/{_SOP}")
    referenced = Dataset()
    referenced.SeriesInstanceUID = "9.9.9"
    referenced.add_new(0x00081190, "UR", _PACS)
    ds.ReferencedSeriesSequence = [referenced]
    buffer = io.BytesIO()
    ds.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


@pytest.mark.parametrize("read", ["metadata", f"instances/{_SOP}/metadata"])
def test_metadata_gives_a_retrieve_url_the_file_holds_without_its_value_at_every_level(folder, read):
    folder.objects = {_key(_SOP): _exported_from_a_pacs()}

    resp = _read(read, params={"url_prefix": _PREFIX})

    [dataset] = resp.json()
    assert dataset["00081190"] == {"vr": "UR"}
    assert dataset["00081115"] == {
        "vr": "SQ",
        "Value": [{"00081190": {"vr": "UR"}, "0020000E": {"vr": "UI", "Value": ["9.9.9"]}}],
    }
    assert dataset["7FE00010"]["BulkDataURI"] == f"{_PREFIX}instances/{_SOP}"
    assert "dcm4chee" not in resp.text


def test_an_instance_entry_gives_its_own_retrieve_url_not_one_the_file_holds(folder):
    folder.objects = {_key(_SOP): _exported_from_a_pacs()}

    resp = _read("instances", params={"url_prefix": _PREFIX})

    [entry] = resp.json()
    assert entry["00081190"] == {"vr": "UR", "Value": [f"{_PREFIX}instances/{_SOP}"]}
    assert "00081115" not in entry and "dcm4chee" not in resp.text


@pytest.mark.parametrize("read", ["instances", "metadata", f"instances/{_SOP}/metadata"])
def test_the_json_answers_give_the_transfer_syntax_an_instance_is_stored_in(folder, read):
    folder.objects = {_key(_SOP): _jpeg()}

    [dataset] = _read(read).json()

    assert dataset["00083002"] == {"vr": "UI", "Value": [JPEGBaseline8Bit]}


_JPEG_FRAMES = [b"\xff\xd8frame1\xff\xd9", b"\xff\xd8frame2\xff\xd9", b"\xff\xd8frame3\xff\xd9"]


def _jpeg() -> bytes:
    ds = dcmread(io.BytesIO(_FILES[_SOP]))
    ds.PixelData = encapsulate(_JPEG_FRAMES)
    ds["PixelData"].VR, ds["PixelData"].is_undefined_length = "OB", True
    ds.file_meta.TransferSyntaxUID = JPEGBaseline8Bit
    buffer = io.BytesIO()
    ds.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


_RELATED = "multipart/related; type="


@pytest.mark.parametrize(
    "read, accept, sent",
    [
        (f"instances/{_SOP}/frames/1,3", "*/*", "image/jpeg"),
        (f"instances/{_SOP}/frames/1,3", f'{_RELATED}"application/octet-stream"; transfer-syntax=*', "image/jpeg"),
        (f"instances/{_SOP}/frames/1,3", f'{_RELATED}"image/jpeg"', "image/jpeg"),
        (f"instances/{_SOP}/frames/1,3", f'{_RELATED}"application/octet-stream"', None),
        (f"instances/{_SOP}/frames/1,3", f'{_RELATED}"image/jpeg"; transfer-syntax={JPEGLosslessSV1}', None),
        (
            f"instances/{_SOP}",
            f'{_RELATED}"application/dicom"; transfer-syntax={JPEGBaseline8Bit}',
            "application/dicom",
        ),
        (f"instances/{_SOP}", f'{_RELATED}"application/dicom"; transfer-syntax={ExplicitVRLittleEndian}', None),
        ("", f'{_RELATED}"application/dicom"', "application/dicom"),
        ("", f'{_RELATED}"application/dicom"; transfer-syntax={ExplicitVRLittleEndian}', None),  # none is read
    ],
)
def test_what_is_stored_is_sent_as_stored_if_accept_admits_it_else_406_before_it_is_read(folder, read, accept, sent):
    folder.objects = {_key(_SOP): _jpeg()}

    resp = _read(read, headers={"Accept": accept})

    if sent is None:
        assert resp.status_code == 406 and resp.json()["detail"].startswith("Accept admits no answer as stored")
        assert [call for call in folder.reads if call[0] == "GetObject" and call[2][0] != 128] == []
    else:
        assert (resp.status_code, resp.headers["content-type"].startswith(f'{_RELATED}"{sent}"')) == (200, True)
        if "frames" in read:
            assert _parts(resp) == [_JPEG_FRAMES[0], _JPEG_FRAMES[2]]


def _stub_store(objects: dict, changed: bool = False):
    """The answers of an S3 store holding ``objects``, all of ETag "0" as ``_store_server`` sends it, as far as the
    DICOM reads ask; ``changed``: every GET finds the object replaced since."""
    namespace = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'

    def answer(method, path, headers):
        if "list-type=2" in path:
            listed = sorted((key, data) for key, data in objects.items() if "/" not in key.removeprefix("p/e/"))
            contents = "".join(
                f"<Contents><Key>{key}</Key><Size>{len(data)}</Size><ETag>&quot;0&quot;</ETag></Contents>"
                for key, data in listed
            )
            folders = "<CommonPrefixes><Prefix>p/e/sub/</Prefix></CommonPrefixes>"
            return (
                200,
                f"<ListBucketResult {namespace}><Name>proj</Name>{contents}{folders}</ListBucketResult>".encode(),
            )
        data = objects.get(unquote(urlsplit(path).path).removeprefix("/proj/"))
        if data is None:
            return 404, b""
        if method == "HEAD":
            return 200, data
        if changed or headers.get("If-Match") != '"0"':
            return 412, b"<Error><Code>PreconditionFailed</Code><Message>Precondition failed.</Message></Error>"
        first, last = map(int, headers["Range"].removeprefix("bytes=").split("-"))
        return 206, data[first : last + 1]

    return answer


def _wire(request: dict) -> tuple:
    """A request the stub store saw, as ``_FakeS3.reads`` records it."""
    url = urlsplit(request["path"])
    if request["method"] == "GET" and url.path == "/proj":
        return "ListObjectsV2", parse_qs(url.query)["prefix"][0]
    key = unquote(url.path).removeprefix("/proj/")
    if request["method"] == "HEAD":
        return "HeadObject", key
    first, last = map(int, request["headers"]["Range"].removeprefix("bytes=").split("-"))
    return "GetObject", key, (first, last - first + 1)


def _reads_of(store) -> list:
    backend = FileDicomReader(store)
    content_type, chunks = backend.retrieve_frames(backend.instance(_FOLDER, _SOP), [1, 3], None)
    with pytest.raises(StorageError) as missing:
        backend.instance(_FOLDER, "1.2.3.9")
    return [
        missing.value.status_code,
        backend.search_instances(backend.series(_FOLDER)),
        backend.retrieve_instance_metadata(backend.instance(_FOLDER, _SOP)),
        [part.content for part in MultipartDecoder(b"".join(chunks), content_type).parts],
    ]


@pytest.mark.usefixtures("no_proxy")
def test_the_reads_through_boto3_send_ranged_gets_on_condition_of_the_etag_as_the_fake_store_answers_them(monkeypatch):
    objects = {
        **{_key(sop_uid): data for sop_uid, data in _FILES.items()},
        "p/e/notes.txt": b"notes",
        "p/e/sub/x": b"x",
    }
    fake = _FakeS3()
    fake.objects, fake.etags = dict(objects), dict.fromkeys(objects, '"0"')

    with _store_server(_stub_store(objects)) as (endpoint, seen):
        answers = _reads_of(_server_backend(endpoint))

    assert answers == _reads_of(_backend(monkeypatch, fake, bucket="proj"))
    assert answers[0] == 404 and answers[3] == [_PIXELS[:16], _PIXELS[32:]]
    assert sorted(map(_wire, seen)) == sorted(fake.reads)
    listings = [parse_qs(urlsplit(request["path"]).query) for request in seen if request["method"] == "GET"]
    assert [listing["delimiter"] for listing in listings if "list-type" in listing] == [["/"], ["/"]]
    gets = [request["headers"] for request in seen if request["method"] == "GET" and "list-type" not in request["path"]]
    assert gets and all(headers["If-Match"] == '"0"' and headers["Range"].startswith("bytes=") for headers in gets)


@pytest.mark.usefixtures("no_proxy")
def test_an_object_changed_since_its_head_is_409_through_boto3():
    with _store_server(_stub_store({_key(_SOP): _FILES[_SOP]}, changed=True)) as (endpoint, seen):
        backend = FileDicomReader(_server_backend(endpoint))
        with pytest.raises(StorageError) as excinfo:
            backend.retrieve_instance_metadata(backend.instance(_FOLDER, _SOP))

    assert (excinfo.value.status_code, excinfo.value.detail) == (409, f"Instance {_SOP} changed while it was read")
    assert [request["method"] for request in seen] == ["HEAD", "GET"]  # a 412 is not retried
