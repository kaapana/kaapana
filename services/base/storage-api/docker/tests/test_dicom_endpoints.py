"""The DICOM reads of an entity's series: the contract both store types keep, against a PACS store whose DICOMweb
endpoint answers as dcm4chee does and against an S3 store's folder of Part-10 files; which location serves them; and
what the PACS store does on its own. What the S3 store does on its own is in ``test_dicom_s3.py``."""

import asyncio
import io
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import requests
from app.api.v1.dicom import (
    retrieve_dicom_bulkdata,
    retrieve_dicom_frames,
    retrieve_dicom_instance,
    retrieve_dicom_rendered,
    retrieve_dicom_series,
)
from app.main import app
from app.models import S3Locator
from app.services.backends.base import StorageBackend
from app.services.dicom_file import (
    Answer,
    BytesSource,
    bulkdata,
    frames,
    instance_part,
    metadata,
    multipart,
    read_header,
    search_entry,
)
from conftest import DCM4CHEE, ENTITY, MINIO, PROJECT, ListSession
from fastapi.testclient import TestClient
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian
from requests_toolbelt.multipart.decoder import MultipartDecoder
from test_backends import _FakeSession
from test_location_endpoints import _client, _located
from tokens import admin_access, admin_headers, headers, token

pytestmark = pytest.mark.usefixtures("stores", "data_api", "locations")

_SOP = "1.2.3.4"
_SERIES_URL = "http://pacs/rs/studies/1.2/series/1.2.3"
_INSTANCE_URL = f"{_SERIES_URL}/instances/{_SOP}"
# The same series as dcm4chee names it once ``dcmRemapRetrieveURL`` has put in the platform's host.
_PUBLIC_URL = "https://kaapana.example:443/dcm4chee-arc/aets/KAAPANA/rs/studies/1.2/series/1.2.3"
_MULTIPART = 'multipart/related; type="application/dicom"; boundary=B'
_DICOM = f"/v1/entities/{ENTITY}/dicom"
_DICOM_JSON = "application/dicom+json"
_BULK = "00400275/0/00091011"  # a bulk data element in a sequence item
_RETRIEVES = {
    f"instances/{_SOP}/frames/1,3": f"{_INSTANCE_URL}/frames/1,3",
    f"instances/{_SOP}/bulkdata/{_BULK}": f"{_INSTANCE_URL}/bulkdata/{_BULK}",
    f"instances/{_SOP}/rendered": f"{_INSTANCE_URL}/rendered",
    f"instances/{_SOP}": _INSTANCE_URL,
    "": _SERIES_URL,
}
_READS = ["instances", "metadata", f"instances/{_SOP}/metadata", *_RETRIEVES]
_HEADER = json.dumps([{"00080018": {"vr": "UI", "Value": [_SOP]}}]).encode()
_LONGEST_UID = "1." * 31 + "12"  # 64 characters, the DICOM maximum


def _qido(sop_uid: str, **attributes) -> dict:
    """The QIDO-RS entry of an instance of the series."""
    return {
        "00080016": {"vr": "UI", "Value": ["1.2.840.10008.5.1.4.1.1.7"]},
        "00080018": {"vr": "UI", "Value": [sop_uid]},
        "00081190": {"vr": "UR", "Value": [f"{_PUBLIC_URL}/instances/{sop_uid}"]},
        **attributes,
    }


class _Raw:
    """A body as urllib3 hands it to ``requests``: one of ``pieces`` per read, the reads and the close recorded."""

    def __init__(self, *pieces: bytes) -> None:
        self.pieces, self.reads, self.closed = list(pieces), 0, False

    def read(self, size=-1, **kwargs) -> bytes:
        self.reads += 1
        return self.pieces.pop(0) if self.pieces else b""

    def close(self) -> None:
        self.closed = True


class _Dicomweb:
    """The PACS store's DICOMweb endpoint behind ``requests.Session``: each GET answered from ``answers`` by URL as
    ``(status, content type, body)``, a QIDO page of ``page`` entries from ``instances`` if it has none there, else
    404; a redirect followed to a login page, as requests does; records each request and each session."""

    def __init__(self) -> None:
        self.instances = [_qido(_SOP)]
        self.page = 2
        self.answers: dict = {
            f"{_SERIES_URL}/metadata": (200, "application/dicom+json", _HEADER),
            f"{_INSTANCE_URL}/metadata": (200, "application/dicom+json", _HEADER),
        }
        self.answers.update({url: (200, _MULTIPART, b"--B--") for url in _RETRIEVES.values()})
        self.requests: list = []
        self.sessions: list = []

    def session(self) -> _FakeSession:
        self.sessions.append(_FakeSession(self.get))
        return self.sessions[-1]

    def get(self, url, params=None, headers=None, stream=False, timeout=None, allow_redirects=True):
        self.requests.append(
            {"url": url, "params": params, "headers": headers, "stream": stream, "allow_redirects": allow_redirects}
        )
        if url in self.answers:
            status, content_type, body = self.answers[url]
        elif url == f"{_SERIES_URL}/instances":
            status, content_type = 200, "application/dicom+json"
            body = json.dumps(self.instances[params["offset"] : params["offset"] + self.page]).encode()
        else:
            status, content_type, body = 404, "text/plain", b"not found"
        if isinstance(body, Exception):
            raise body
        if 300 <= status < 400 and allow_redirects:
            status, content_type, body = 200, "text/html", b"<html>login</html>"
        response = requests.Response()
        response.status_code, response.url = status, url
        response.headers["Content-Type"] = content_type
        response.raw = body if isinstance(body, _Raw) else _Raw(body)
        return response


@pytest.fixture
def dicomweb(monkeypatch, locations) -> _Dicomweb:
    """The DICOMweb endpoint of the PACS store, which holds the newest location of ``ENTITY``."""
    fake = _Dicomweb()
    monkeypatch.setattr(requests, "Session", fake.session)
    _located(locations, store="dcm4chee", study_uid="1.2", series_uid="1.2.3")
    return fake


def _url(read: str, entity_id: str = ENTITY) -> str:
    return f"/v1/entities/{entity_id}/dicom" + (f"/{read}" if read else "")


def _read(read: str, client: TestClient | None = None, **kwargs):
    return (client or _client()).get(_url(read), **kwargs)


_PIXELS = bytes(range(48))  # three frames of 4x4 pixels of 8 bits
_BULK_VALUE = bytes(range(256)) * 8


def _instance(sop_uid: str) -> bytes:
    """A Part-10 file of an instance of the series, with three frames and a bulk data element at ``_BULK``."""
    item = Dataset()
    item.add_new(0x00090010, "LO", "KAAPANA")
    item.add_new(0x00091011, "OB", _BULK_VALUE)
    ds = Dataset()
    ds.SOPClassUID, ds.SOPInstanceUID = "1.2.840.10008.5.1.4.1.1.7", sop_uid
    ds.StudyInstanceUID, ds.SeriesInstanceUID = "1.2", "1.2.3"
    ds.Rows, ds.Columns, ds.SamplesPerPixel, ds.PhotometricInterpretation = 4, 4, 1, "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 8, 8, 7, 0
    ds.NumberOfFrames = 3
    ds.RequestAttributesSequence = [item]
    ds.PixelData = _PIXELS
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID, ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPClassUID, sop_uid
    buffer = io.BytesIO()
    ds.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


_FILES = {sop_uid: _instance(sop_uid) for sop_uid in (_SOP, "1.2.3.5")}


def _on_the_pacs_host(dicom_json) -> bytes:
    """``dicom_json`` with its URLs as dcm4chee gives them, on the platform's host."""
    return json.dumps(dicom_json).replace('"instances/', f'"{_PUBLIC_URL}/instances/').encode()


def _sent(answer: Answer) -> tuple:
    content_type, chunks = multipart(answer)
    return 200, content_type, _Raw(*chunks)


class _PacsSeries:
    """The series in the PACS store, whose DICOMweb endpoint answers each read of ``_FILES`` the shared tests make."""

    def __init__(self, monkeypatch, locations) -> None:
        self.dicomweb = fake = _Dicomweb()
        found = {sop_uid: read_header(BytesSource(data)) for sop_uid, data in _FILES.items()}
        fake.instances = [json.loads(_on_the_pacs_host(search_entry(header))) for header in found.values()]
        fake.answers[f"{_SERIES_URL}/metadata"] = (
            200,
            _DICOM_JSON,
            _on_the_pacs_host(list(map(metadata, found.values()))),
        )
        fake.answers[_SERIES_URL] = _sent(
            Answer("application/dicom", None, [instance_part(h.source) for h in found.values()])
        )
        for sop_uid, header in found.items():
            url, syntax = f"{_SERIES_URL}/instances/{sop_uid}", header.transfer_syntax
            fake.answers[f"{url}/metadata"] = (200, _DICOM_JSON, _on_the_pacs_host([metadata(header)]))
            fake.answers[url] = _sent(Answer("application/dicom", syntax, [instance_part(header.source, syntax)]))
            fake.answers[f"{url}/frames/1,3"] = _sent(frames(header, [1, 3]))
            fake.answers[f"{url}/bulkdata/{_BULK}"] = _sent(bulkdata(header, _BULK))
        monkeypatch.setattr(requests, "Session", fake.session)
        _located(locations, store="dcm4chee", study_uid="1.2", series_uid="1.2.3")

    def calls(self) -> list:
        return self.dicomweb.requests

    def reads(self) -> int:
        """The reads of the bodies of the PACS's answers so far."""
        return sum(body.reads for _, _, body in self.dicomweb.answers.values() if isinstance(body, _Raw))

    def lengthen(self) -> None:
        self.dicomweb.answers[_SERIES_URL] = (200, _MULTIPART, _Raw(*[b"x" * 1024] * 1000))

    def released(self) -> bool:
        """Whether the series answer was closed before it was read to its end, and every session closed."""
        raw = self.dicomweb.answers[_SERIES_URL][2]
        return raw.closed and bool(raw.pieces) and all(session.closed for session in self.dicomweb.sessions)


class _S3Series:
    """The series in a folder of the S3 store: each file of ``_FILES`` as the object ``<SOPInstanceUID>.dcm``."""

    def __init__(self, s3, locations) -> None:
        self.s3 = s3
        s3.objects.update({f"p/e/{sop_uid}.dcm": data for sop_uid, data in _FILES.items()})
        _located(locations)

    def calls(self) -> list:
        return self.s3.reads

    def reads(self) -> int:
        """The GETs of objects so far."""
        return sum(read[0] == "GetObject" for read in self.s3.reads)

    def lengthen(self) -> None:
        self.s3.objects.update({f"p/e/1.2.4.{n}.dcm": b"x" * 1024 for n in range(1000)})

    def released(self) -> bool:
        """Whether fewer objects were read than the series has, and every GET closed."""
        return self.reads() < len(self.s3.objects) and len(self.s3.closed) == self.reads()


@pytest.fixture(params=["pacs", "s3"])
def series(request, monkeypatch, s3, locations):
    """The DICOM series of ``ENTITY``, the instances of ``_FILES``, in a store of the type the parameter names."""
    return _PacsSeries(monkeypatch, locations) if request.param == "pacs" else _S3Series(s3, locations)


def _bulk_uris(dataset: dict) -> list:
    """Each BulkDataURI in ``dataset``, its sequence items included."""
    found = []
    for attribute in dataset.values():
        found += [attribute["BulkDataURI"]] if "BulkDataURI" in attribute else []
        for item in attribute.get("Value", []) if attribute["vr"] == "SQ" else []:
            found += _bulk_uris(item)
    return found


# The contract of both store types


def test_instances_list_each_instance_with_its_retrieve_url_relative_to_the_dicom_root(series):
    resp = _read("instances")

    assert (resp.status_code, resp.headers["content-type"]) == (200, _DICOM_JSON)
    retrieve_urls = {entry["00080018"]["Value"][0]: entry["00081190"] for entry in resp.json()}
    assert retrieve_urls == {sop_uid: {"vr": "UR", "Value": [f"instances/{sop_uid}"]} for sop_uid in _FILES}


def test_metadata_gives_each_header_with_bulk_data_by_uris_the_dicom_routes_serve(series):
    resp = _read("metadata")

    assert (resp.status_code, resp.headers["content-type"]) == (200, _DICOM_JSON)
    uris = {dataset["00080018"]["Value"][0]: sorted(_bulk_uris(dataset)) for dataset in resp.json()}
    assert uris == {uid: [f"instances/{uid}", f"instances/{uid}/bulkdata/{_BULK}"] for uid in _FILES}
    assert [_read(uri).status_code for uri in uris[_SOP]] == [200, 200]


def test_instance_metadata_is_the_header_of_that_instance(series):
    resp = _read(f"instances/{_SOP}/metadata")

    assert (resp.status_code, resp.headers["content-type"]) == (200, _DICOM_JSON)
    [dataset] = resp.json()
    assert dataset["00080018"] == {"vr": "UI", "Value": [_SOP]}
    assert sorted(_bulk_uris(dataset)) == [f"instances/{_SOP}", f"instances/{_SOP}/bulkdata/{_BULK}"]


_JSON_READS = ["instances", "metadata", f"instances/{_SOP}/metadata"]


@pytest.mark.parametrize(
    "prefix",
    [f"/project/{PROJECT}/dicomweb-api/studies/1.2/series/1.2.3/", "http://dicomweb-api.services.svc/studies/1/"],
    ids=["path", "url"],
)
@pytest.mark.parametrize("read", _JSON_READS)
def test_a_json_read_puts_each_url_after_the_url_prefix_asked_for(series, read, prefix):
    relative = _read(read)

    resp = _read(read, params={"url_prefix": prefix})

    assert (resp.status_code, resp.headers["content-type"]) == (200, _DICOM_JSON)
    assert '"instances/' in relative.text
    assert resp.text == relative.text.replace('"instances/', f'"{prefix}instances/')


@pytest.mark.parametrize(
    "prefix",
    [
        "/",
        "/ab/" + "a/" * 510,
        "https://kaapana.example:443/dicomweb-api/",
        "http://[fd00::1]:8080/",
        "http://10.1.2.3/x.y_z~-/",
        "http://host:65535/",
        "/a/..b/.../",
    ],
    ids=["root", "longest", "https", "ipv6", "unreserved", "highest-port", "dots-in-a-segment"],
)
def test_a_url_prefix_of_a_path_or_an_http_url_ending_in_a_slash_is_taken(dicomweb, prefix):
    resp = _read("instances", params={"url_prefix": prefix})

    assert resp.status_code == 200
    assert resp.json()[0]["00081190"] == {"vr": "UR", "Value": [f"{prefix}instances/{_SOP}"]}


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "dicomweb-api/",
        "//evil.example/",
        "/dicomweb-api",
        "/dicomweb-api//studies/",
        "ftp://host/",
        "javascript:alert(1)//",
        "http://host",
        "http://user@host/",
        "http://host:123456/",
        "http://host:65536/",
        "http://host:99999/",
        "/./",
        "/../",
        "/a/./b/",
        "/a/../b/",
        "http://host/../",
        "http://host/a?b=/",
        "/a#b/",
        "/a b/",
        '/a"b/',
        "/a\\b/",
        "/a%2Fb/",
        "/a/\n",
        "/" + "a/" * 512,
    ],
)
@pytest.mark.parametrize("read", _JSON_READS)
def test_an_invalid_url_prefix_is_400_before_anything_is_asked(dicomweb, data_api, read, prefix):
    resp = _read(read, params={"url_prefix": prefix})

    assert (resp.status_code, resp.json()) == (400, {"detail": f"Invalid URL prefix {prefix!r}"})
    assert (data_api.requests, dicomweb.requests) == ([], [])


@pytest.mark.parametrize(
    "read, media_type, parts",
    [
        (f"instances/{_SOP}/frames/1,3", "application/octet-stream", [_PIXELS[:16], _PIXELS[32:]]),
        (f"instances/{_SOP}/bulkdata/{_BULK}", "application/octet-stream", [_BULK_VALUE]),
        (f"instances/{_SOP}", "application/dicom", [_FILES[_SOP]]),
        ("", "application/dicom", sorted(_FILES.values())),
    ],
    ids=["frames", "bulkdata", "instance", "series"],
)
def test_a_retrieve_is_a_multipart_of_what_is_stored(series, read, media_type, parts):
    resp = _read(read)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(f'multipart/related; type="{media_type}"')
    assert (resp.headers["content-disposition"], resp.headers["x-content-type-options"]) == ("attachment", "nosniff")
    sent = [part.content for part in MultipartDecoder(resp.content, resp.headers["content-type"]).parts]
    assert (sorted(sent) if read == "" else sent) == parts  # the order of a series' instances is the store's


@pytest.mark.parametrize(
    "read",
    [
        "instances/1.2.3.9/metadata",
        "instances/1.2.3.9/frames/1",
        f"instances/1.2.3.9/bulkdata/{_BULK}",
        "instances/1.2.3.9/rendered",
        "instances/1.2.3.9",
    ],
    ids=["metadata", "frames", "bulkdata", "rendered", "instance"],
)
def test_a_read_of_an_instance_the_series_does_not_have_is_404(series, read):
    resp = _read(read)

    assert resp.status_code == 404
    assert "1.2.3.9" in resp.json()["detail"]


_ROUTES = {
    f"instances/{_SOP}/frames/1,3": lambda stores: retrieve_dicom_frames(
        UUID(ENTITY), _SOP, "1,3", None, admin_access(), ListSession(), stores
    ),
    f"instances/{_SOP}/bulkdata/{_BULK}": lambda stores: retrieve_dicom_bulkdata(
        UUID(ENTITY), _SOP, _BULK, None, admin_access(), ListSession(), stores
    ),
    f"instances/{_SOP}": lambda stores: retrieve_dicom_instance(
        UUID(ENTITY), _SOP, None, admin_access(), ListSession(), stores
    ),
    "": lambda stores: retrieve_dicom_series(UUID(ENTITY), None, admin_access(), ListSession(), stores),
}


@pytest.mark.parametrize("read", _ROUTES, ids=["frames", "bulkdata", "instance", "series"])
def test_a_retrieve_answers_before_it_reads_what_it_sends(series, stores, read):
    async def scenario():
        response = await _ROUTES[read](stores)
        answered = series.reads()
        return answered, b"".join([chunk async for chunk in response.body_iterator])

    answered, body = asyncio.run(scenario())

    assert answered < series.reads() and body
    if read == "":
        assert answered == 0  # nothing of a series is read before the answer starts


def test_a_retrieve_releases_the_store_when_the_client_leaves(series):
    series.lengthen()
    left, started = asyncio.Event(), []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # what uvicorn reports
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": _DICOM,
        "raw_path": _DICOM.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"authorization", admin_headers()["Authorization"].encode())],
        "client": ("127.0.0.1", 1),
        "server": ("s", 80),
    }

    async def receive():
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        started.extend([message["status"]] if message["type"] == "http.response.start" else [])
        if message["type"] == "http.response.body" and message.get("body"):
            left.set()

    asyncio.run(app(scope, receive, send))

    assert started == [200] and series.released()


# The PACS store's own


def test_instances_are_the_qido_answer_of_every_page(dicomweb):
    dicomweb.instances = [_qido(f"1.2.3.{n}", **{"00200013": {"vr": "IS", "Value": [n]}}) for n in range(5)]

    resp = _read("instances")

    assert (resp.status_code, resp.headers["content-type"]) == (200, "application/dicom+json")
    assert [entry["00200013"]["Value"] for entry in resp.json()] == [[0], [1], [2], [3], [4]]
    assert [request["params"]["offset"] for request in dicomweb.requests] == [0, 2, 4, 5]
    assert {request["headers"] for request in dicomweb.requests} == {None}  # storage-api's own access: no token


def test_instances_retrieve_urls_are_relative_to_the_series(dicomweb):
    dicomweb.instances = [_qido(_SOP), _qido("1.2.3.5", **{"00081190": {"vr": "UR", "Value": [_SERIES_URL]}})]

    resp = _read("instances")

    assert [entry["00081190"] for entry in resp.json()] == [{"vr": "UR", "Value": [f"instances/{_SOP}"]}, {"vr": "UR"}]


def test_instances_of_a_series_the_pacs_lists_none_of_are_404(dicomweb):
    dicomweb.instances = []

    resp = _read("instances")

    assert (resp.status_code, resp.json()) == (404, {"detail": "No instances in series 1.2.3"})


@pytest.mark.parametrize(
    "url, relative",
    [
        (_INSTANCE_URL, f"instances/{_SOP}"),
        (f"{_PUBLIC_URL}/instances/{_SOP}/frames/1", f"instances/{_SOP}/frames/1"),
        (f"{_SERIES_URL}/instances/{_SOP}/bulkdata/7fe00010", f"instances/{_SOP}/bulkdata/7fe00010"),
        (
            f"{_PUBLIC_URL}/instances/{_SOP}/bulkdata/00400275/0/00400008",
            f"instances/{_SOP}/bulkdata/00400275/0/00400008",
        ),
        (f"{_INSTANCE_URL}/bulkdata/7fe00010?offset=0&length=8", None),
        (f"{_INSTANCE_URL}#frame", None),
        (f"{_INSTANCE_URL}/metadata", f"instances/{_SOP}/metadata"),
        (f"{_INSTANCE_URL}/rendered", None),
        (f"{_INSTANCE_URL}/metadata/x", None),
        (f"{_INSTANCE_URL}/", None),
        (f"{_INSTANCE_URL}/frames/0", None),
        (f"{_INSTANCE_URL}/bulkdata/../../../1.9", None),
        (f"{_SERIES_URL}/instances/1..2", None),
        (f"{_SERIES_URL}/instances/{_LONGEST_UID}", f"instances/{_LONGEST_UID}"),
        (f"{_SERIES_URL}/instances/{_LONGEST_UID}1", None),
        (f"{_SERIES_URL}/instances/", None),
        ("http://[/studies/1.2/series/1.2.3/instances/1.2.3.4", None),
        (_SERIES_URL, None),
        (f"http://pacs/rs/studies/1.2/series/1.2.4/instances/{_SOP}", None),
        (f"http://pacs/rs/studies/1.9/series/1.2.3/instances/{_SOP}", None),
        (f"instances/{_SOP}", None),
        (7, None),
    ],
    ids=[
        "instance",
        "frames-on-the-public-host",
        "bulkdata",
        "nested-bulkdata",
        "query",
        "fragment",
        "instance-metadata",
        "rendered",
        "below-instance-metadata",
        "trailing-slash",
        "frame-zero",
        "dot-segments",
        "invalid-uid",
        "longest-uid",
        "too-long-uid",
        "no-uid",
        "unparsable",
        "series-root",
        "other-series",
        "other-study",
        "relative",
        "no-string",
    ],
)
def test_a_pacs_url_is_relative_to_the_series_only_if_a_dicom_route_serves_it(url, relative):
    from app.services.backends.pacs import _below_series

    assert _below_series(url, "/studies/1.2/series/1.2.3/instances/") == relative


def test_metadata_is_the_series_metadata_with_its_urls_relative_to_the_series(dicomweb):
    elsewhere = f"http://pacs/rs/studies/1.2/series/1.2.4/instances/{_SOP}"
    metadata = [
        {
            "00080018": {"vr": "UI", "Value": [_SOP]},
            "00081190": {"vr": "UR", "Value": [elsewhere, f"{_PUBLIC_URL}/instances/{_SOP}"]},
            "00282000": {"vr": "OB", "BulkDataURI": f"{_INSTANCE_URL}/bulkdata/00282000"},
            "00420011": {"vr": "OB", "BulkDataURI": f"{_INSTANCE_URL}?offset=0&length=8"},
            "00400275": {
                "vr": "SQ",
                "Value": [
                    {
                        "00081190": {"vr": "UR", "Value": [elsewhere]},
                        "7FE00010": {"vr": "OW", "BulkDataURI": f"{_PUBLIC_URL}/instances/{_SOP}/frames/1"},
                    }
                ],
            },
            "00081115": {"vr": "SQ"},
            "7FE00010": {"vr": "OW", "BulkDataURI": f"{_PUBLIC_URL}/instances/{_SOP}"},
        }
    ]
    dicomweb.answers[f"{_SERIES_URL}/metadata"] = (200, "application/dicom+json", json.dumps(metadata).encode())

    resp = _read("metadata")

    assert (resp.status_code, resp.headers["content-type"]) == (200, "application/dicom+json")
    assert resp.json() == [
        {
            "00080018": {"vr": "UI", "Value": [_SOP]},
            "00081190": {"vr": "UR", "Value": [f"instances/{_SOP}"]},
            "00282000": {"vr": "OB", "BulkDataURI": f"instances/{_SOP}/bulkdata/00282000"},
            "00420011": {"vr": "OB"},
            "00400275": {
                "vr": "SQ",
                "Value": [
                    {"00081190": {"vr": "UR"}, "7FE00010": {"vr": "OW", "BulkDataURI": f"instances/{_SOP}/frames/1"}}
                ],
            },
            "00081115": {"vr": "SQ"},
            "7FE00010": {"vr": "OW", "BulkDataURI": f"instances/{_SOP}"},
        }
    ]
    assert dicomweb.requests == [
        {
            "url": f"{_SERIES_URL}/metadata",
            "params": None,
            "headers": {"Accept": "application/dicom+json"},
            "stream": False,
            "allow_redirects": True,
        }
    ]


def test_metadata_drops_a_url_that_does_not_parse(dicomweb):
    metadata = [
        {
            "0040A375": {"vr": "SQ", "Value": [{"00081190": {"vr": "UR", "Value": ["http://["]}}]},
            "00282000": {"vr": "OB", "BulkDataURI": "http://[/studies/1.2/series/1.2.3/instances/1.2.3.4"},
        }
    ]
    dicomweb.answers[f"{_SERIES_URL}/metadata"] = (200, "application/dicom+json", json.dumps(metadata).encode())

    resp = _read("metadata")

    assert (resp.status_code, resp.json()) == (
        200,
        [{"0040A375": {"vr": "SQ", "Value": [{"00081190": {"vr": "UR"}}]}, "00282000": {"vr": "OB"}}],
    )


@pytest.mark.parametrize(
    "answer, status, detail",
    [
        ((404, "text/plain", b""), 404, "No instances in series 1.2.3"),
        ((204, "text/plain", b""), 404, "No instances in series 1.2.3"),
        ((200, "application/dicom+json", b"[]"), 404, "No instances in series 1.2.3"),
        ((206, "application/dicom+json", _HEADER), 502, "DICOMweb request failed with HTTP 206"),
        ((503, "text/plain", b""), 502, "DICOMweb request failed with HTTP 503"),
        ((200, "text/html", b"<html>"), 502, "DICOMweb endpoint answered with invalid JSON"),
        (
            (200, "application/dicom+json", b'{"00080018": {}}'),
            502,
            "DICOMweb endpoint answered with invalid DICOM JSON",
        ),
        ((200, "application/dicom+json", b"[7]"), 502, "DICOMweb endpoint answered with invalid DICOM JSON"),
        (
            (200, "application/dicom+json", b'[{"00189087": {"vr": "FD", "Value": [NaN]}}]'),
            502,
            "DICOMweb endpoint answered with invalid DICOM JSON",
        ),
        ((200, "text/plain", requests.ConnectionError("refused")), 502, "DICOMweb endpoint unreachable"),
    ],
    ids=["404", "204", "empty", "206", "5xx", "not-json", "not-a-list", "not-datasets", "nan", "unreachable"],
)
def test_metadata_maps_the_pacs_answer(dicomweb, answer, status, detail):
    dicomweb.answers[f"{_SERIES_URL}/metadata"] = answer

    resp = _read("metadata")

    assert (resp.status_code, resp.json()) == (status, {"detail": detail})


def test_instance_metadata_is_the_header_of_that_instance_with_its_urls_relative_to_the_series(dicomweb):
    elsewhere = f"http://pacs/rs/studies/1.2/series/1.2.4/instances/{_SOP}/bulkdata/00420011"
    header = [
        {
            "00080018": {"vr": "UI", "Value": [_SOP]},
            "00282000": {"vr": "OB", "BulkDataURI": f"{_PUBLIC_URL}/instances/{_SOP}/bulkdata/00282000"},
            "00420011": {"vr": "OB", "BulkDataURI": elsewhere},
        }
    ]
    dicomweb.answers[f"{_INSTANCE_URL}/metadata"] = (200, "application/dicom+json", json.dumps(header).encode())

    resp = _read(f"instances/{_SOP}/metadata")

    assert (resp.status_code, resp.headers["content-type"]) == (200, "application/dicom+json")
    assert resp.json() == [
        {
            "00080018": {"vr": "UI", "Value": [_SOP]},
            "00282000": {"vr": "OB", "BulkDataURI": f"instances/{_SOP}/bulkdata/00282000"},
            "00420011": {"vr": "OB"},
        }
    ]
    assert dicomweb.requests == [
        {
            "url": f"{_INSTANCE_URL}/metadata",
            "params": None,
            "headers": {"Accept": "application/dicom+json"},
            "stream": False,
            "allow_redirects": True,
        }
    ]


@pytest.mark.parametrize("status, body", [(404, b""), (204, b""), (200, b"[]")], ids=["404", "204", "empty"])
def test_metadata_of_an_instance_the_pacs_does_not_have_is_404(dicomweb, status, body):
    dicomweb.answers[f"{_SERIES_URL}/instances/1.2.3.9/metadata"] = (status, "application/dicom+json", body)

    resp = _read("instances/1.2.3.9/metadata")

    assert (resp.status_code, resp.json()) == (404, {"detail": "No instance 1.2.3.9 in series 1.2.3"})


@pytest.mark.parametrize("read, url", _RETRIEVES.items(), ids=["frames", "bulkdata", "rendered", "instance", "series"])
def test_a_retrieve_streams_the_pacs_answer_in_its_media_type(dicomweb, read, url):
    content_type = 'multipart/related; type="application/octet-stream"; transfer-syntax=*; boundary=Frames'
    dicomweb.answers[url] = (200, content_type, _Raw(b"--Frames\r\n", b"pixels", b"\r\n--Frames--\r\n"))

    resp = _read(read)

    assert (resp.status_code, resp.content) == (200, b"--Frames\r\npixels\r\n--Frames--\r\n")
    assert resp.headers["content-type"] == content_type
    assert (resp.headers["content-disposition"], resp.headers["x-content-type-options"]) == ("attachment", "nosniff")
    assert dicomweb.requests == [
        {"url": url, "params": None, "headers": {"Accept": "*/*"}, "stream": True, "allow_redirects": True}
    ]
    assert [session.closed for session in dicomweb.sessions] == [True]


def test_frames_are_negotiated_by_the_pacs_from_the_caller_accept(dicomweb):
    accept = 'multipart/related; type="application/octet-stream"; transfer-syntax=*'

    resp = _read(f"instances/{_SOP}/frames/1,3", headers={"Accept": accept})

    assert resp.status_code == 200
    assert dicomweb.requests[0]["headers"] == {"Accept": accept}


def test_a_retrieve_without_accept_adds_none_so_the_http_library_default_applies(dicomweb):
    client = _client()
    del client.headers["accept"]

    resp = _read("", client)

    assert resp.status_code == 200
    assert dicomweb.requests[0]["headers"] is None


_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"  # the start of a PNG file
_RENDERING = {"viewport": "512,512", "window": "40,400,linear", "quality": "90", "annotation": "patient"}


@pytest.mark.parametrize("params", [None, _RENDERING], ids=["as-slim-asks", "rendering-parameters"])
def test_a_rendered_instance_is_the_pacs_image_as_it_sends_it_asked_for_without_parameters(dicomweb, params):
    url = f"{_INSTANCE_URL}/rendered"
    dicomweb.answers[url] = (200, "image/png", _Raw(_PNG[:5], _PNG[5:]))

    resp = _read(f"instances/{_SOP}/rendered", headers={"Accept": "image/png"}, params=params)

    assert (resp.status_code, resp.headers["content-type"], resp.content) == (200, "image/png", _PNG)
    assert (resp.headers["content-disposition"], resp.headers["x-content-type-options"]) == ("attachment", "nosniff")
    assert dicomweb.requests == [
        {"url": url, "params": None, "headers": {"Accept": "image/png"}, "stream": True, "allow_redirects": True}
    ]
    assert [session.closed for session in dicomweb.sessions] == [True]


@pytest.mark.parametrize(
    "answer, status, detail",
    [
        (404, 404, None),
        (406, 406, "The PACS answers in none of the media types of Accept: */*"),
        (206, 502, "DICOMweb request failed with HTTP 206"),  # dcm4chee left out instances it could not read
        (400, 502, "DICOMweb request failed with HTTP 400"),
        (503, 502, "DICOMweb request failed with HTTP 503"),
        (requests.ConnectionError("refused"), 502, "DICOMweb endpoint unreachable"),
    ],
    ids=["404", "406", "206", "400", "5xx", "unreachable"],
)
@pytest.mark.parametrize("read, url", _RETRIEVES.items(), ids=["frames", "bulkdata", "rendered", "instance", "series"])
def test_a_retrieve_maps_the_pacs_answer_and_closes_it(dicomweb, read, url, answer, status, detail):
    raw = _Raw(b"answer")
    dicomweb.answers[url] = (answer, "text/plain", raw) if isinstance(answer, int) else (200, "", answer)

    resp = _read(read)

    assert resp.status_code == status
    if detail is not None:
        assert resp.json() == {"detail": detail}
    assert "pacs" not in resp.json()["detail"]
    assert [session.closed for session in dicomweb.sessions] == [True]
    assert raw.closed is isinstance(answer, int)


@pytest.mark.parametrize(
    "url, route",
    [
        (_SERIES_URL, lambda stores: retrieve_dicom_series(UUID(ENTITY), None, admin_access(), ListSession(), stores)),
        (
            f"{_INSTANCE_URL}/rendered",
            lambda stores: retrieve_dicom_rendered(UUID(ENTITY), _SOP, None, admin_access(), ListSession(), stores),
        ),
    ],
    ids=["series", "rendered"],
)
def test_a_retrieve_passes_each_chunk_of_the_pacs_answer_on_as_read(dicomweb, stores, url, route):
    raw = _Raw(b"--B\r\n", b"instance", b"\r\n--B--\r\n")
    dicomweb.answers[url] = (200, _MULTIPART, raw)

    async def scenario():
        response = await route(stores)
        answered = raw.reads
        return answered, [chunk async for chunk in response.body_iterator]

    answered, chunks = asyncio.run(scenario())

    assert answered == 0
    assert chunks == [b"--B\r\n", b"instance", b"\r\n--B--\r\n"]
    assert [session.closed for session in dicomweb.sessions] == [True]


def test_a_uid_of_64_characters_and_frame_numbers_of_9_digits_are_asked_of_the_pacs_as_given(dicomweb):
    _read(f"instances/{_LONGEST_UID}/frames/999999999,1")

    assert [request["url"] for request in dicomweb.requests] == [
        f"{_SERIES_URL}/instances/{_LONGEST_UID}/frames/999999999,1"
    ]


# Refusals before any store is asked, of both store types

_INVALID = [
    "instances/1..2",
    "instances/1.2.x",
    "instances/%2E%2E",
    "instances/1.2%203",
    "instances/1..2/metadata",
    "instances/%2E%2E/metadata",
    f"instances/{_LONGEST_UID}1",
    f"instances/{_LONGEST_UID}1/metadata",
    f"instances/{_LONGEST_UID}1/frames/1",
    f"instances/{_SOP}/frames/1000000000",
    f"instances/{_SOP}/frames/1{'0' * 4400}",
    f"instances/{_SOP}/frames/0",
    f"instances/{_SOP}/frames/01",
    f"instances/{_SOP}/frames/1,,2",
    f"instances/{_SOP}/frames/1,",
    f"instances/{_SOP}/frames/-1",
    f"instances/{_SOP}/frames/1.5",
    "instances/1..2/frames/1",
    f"instances/{_SOP}/bulkdata/%2E%2E/%2E%2E/%2E%2E/1.9",
    f"instances/{_SOP}/bulkdata/7FE00010/",
    f"instances/{_SOP}/bulkdata/7FE00010//0",
    f"instances/{_SOP}/bulkdata/7FE0.0010",
    f"instances/{_SOP}/bulkdata/7FE00010%3Foffset=0",
    "instances/1..2/bulkdata/7FE00010",
    "instances/1..2/rendered",
    "instances/%2E%2E/rendered",
    f"instances/{_LONGEST_UID}1/rendered",
]


@pytest.mark.parametrize("read", _INVALID)
def test_an_invalid_uid_frame_list_or_bulk_data_path_is_400_before_anything_is_asked(series, data_api, read):
    resp = _read(read)

    assert resp.status_code == 400
    assert (data_api.requests, series.calls()) == ([], [])


def test_a_uid_of_64_characters_and_frame_numbers_of_9_digits_are_asked_for(series):
    resp = _read(f"instances/{_LONGEST_UID}/frames/999999999,1")

    assert resp.status_code == 404 and series.calls()


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_of_an_entity_data_api_does_not_return_is_404_without_a_store_request(series, read):
    entity_id = str(uuid4())

    resp = _client().get(_url(read, entity_id), headers=headers(token(read=[PROJECT])))

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {entity_id} not found"})
    assert series.calls() == []


@pytest.mark.parametrize(
    "rights, status",
    [({"read": [PROJECT]}, 200), ({"write": [PROJECT]}, 403), ({"read": [str(uuid4())]}, 403)],
    ids=["reader", "writer_only", "reader_elsewhere"],
)
@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_needs_data_read_in_the_entity_project(series, read, rights, status):
    resp = _read(read, TestClient(app, headers=headers(token("caller", **rights))))

    rendered_from_files = isinstance(series, _S3Series) and read.endswith("/rendered")  # refused past the access check
    assert resp.status_code == (501 if rendered_from_files and status == 200 else status)
    if status == 403:
        assert resp.json() == {"detail": f"DATA_READ is not granted in project {PROJECT}"}
        assert series.calls() == []


# Which location serves the DICOM reads


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_of_an_entity_whose_locations_hold_no_series_is_404(dicomweb, s3, locations, read):
    locations.clear()
    s3.objects = {"p/e/a.json": b"{}", "p/e/sub/1.2.3.4.dcm": _FILES[_SOP], "q/e/1.2.3.4.dcm": _FILES[_SOP]}
    _located(locations)
    _located(locations, key="q/e/1.2.3.4.dcm")  # one object is no series, however it is named

    resp = _read(read)

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {ENTITY} holds no DICOM series"})
    named = [("HeadObject", "p/e/1.2.3.4.dcm")] if read.startswith(f"instances/{_SOP}") else []
    assert s3.reads == [*named, ("ListObjectsV2", "p/e/")]
    assert dicomweb.requests == []


class _NoDicomReads(StorageBackend):
    locator_model = S3Locator


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_of_an_entity_only_in_stores_of_a_type_without_dicom_reads_is_501(stores, locations, read):
    stores.backends["minio"] = _NoDicomReads(SimpleNamespace(type="nfs", download_precedence=0))
    locations.clear()
    _located(locations)

    resp = _read(read)

    assert (resp.status_code, resp.json()) == (
        501,
        {"detail": "DICOM reads from a store of type 'nfs' are not supported yet"},
    )


def test_a_dicom_read_skips_a_location_first_in_download_order_that_holds_no_series_at_one_listing(
    install_stores, dicomweb, s3, locations
):
    install_stores({"default_upload_store": "minio", "stores": [{**MINIO, "download_precedence": 10}, DCM4CHEE]})
    s3.objects = {"p/e/report.pdf": b"%PDF", "p/e/sub/1.2.3.4.dcm": _FILES[_SOP]}
    _located(locations)

    resp = _read("")

    assert resp.status_code == 200
    assert s3.reads == [("ListObjectsV2", "p/e/")]
    assert [request["url"] for request in dicomweb.requests] == [_SERIES_URL]


def test_a_dicom_read_takes_an_s3_location_first_in_download_order_that_holds_a_series(
    install_stores, dicomweb, s3, locations
):
    install_stores({"default_upload_store": "minio", "stores": [{**MINIO, "download_precedence": 10}, DCM4CHEE]})
    s3.objects = {"p/e/report.pdf": b"%PDF", "p/e/1.2.3.4.dcm": _FILES[_SOP]}
    _located(locations)

    resp = _read("instances")

    assert [entry["00080018"]["Value"] for entry in resp.json()] == [[_SOP]]
    assert dicomweb.requests == []


_RANKED = {
    "default_upload_store": "minio",
    "stores": [MINIO, DCM4CHEE, {**MINIO, "id": "archive", "download_precedence": 10}],
}


def test_a_read_of_an_instance_in_the_first_location_in_download_order_costs_its_head_alone(
    install_stores, dicomweb, s3, locations
):
    install_stores(_RANKED)
    s3.objects = {f"a/e/{_SOP}.dcm": _FILES[_SOP]}
    _located(locations, store="archive", key="a/e/", is_prefix=True)

    resp = _read(f"instances/{_SOP}/frames/1")

    assert resp.status_code == 200
    key = f"a/e/{_SOP}.dcm"
    assert [read[:2] for read in s3.reads] == [("HeadObject", key), ("GetObject", key), ("GetObject", key)]
    assert dicomweb.requests == []


def test_a_read_of_an_instance_the_first_location_holding_a_series_lacks_is_404(
    install_stores, dicomweb, s3, locations
):
    install_stores(_RANKED)
    s3.objects = {f"a/e/{_SOP}.dcm": _FILES[_SOP], "p/e/1.2.3.9.dcm": _FILES["1.2.3.5"]}
    _located(locations, key="p/e/", is_prefix=True)
    _located(locations, store="archive", key="a/e/", is_prefix=True)

    resp = _read("instances/1.2.3.9/metadata")

    assert (resp.status_code, resp.json()) == (404, {"detail": "No instance 1.2.3.9 in the series"})
    assert s3.reads == [("HeadObject", "a/e/1.2.3.9.dcm"), ("ListObjectsV2", "a/e/")]
    assert dicomweb.requests == []


def test_a_read_of_an_instance_skips_a_first_location_that_holds_no_series(install_stores, dicomweb, s3, locations):
    install_stores(_RANKED)
    s3.objects = {"a/e/report.pdf": b"%PDF", f"p/e/{_SOP}.dcm": _FILES[_SOP]}
    locations.clear()
    _located(locations, key="p/e/", is_prefix=True)
    _located(locations, store="archive", key="a/e/", is_prefix=True)

    resp = _read(f"instances/{_SOP}/metadata")

    assert resp.status_code == 200
    assert [read[:2] for read in s3.reads] == [
        ("HeadObject", f"a/e/{_SOP}.dcm"),
        ("ListObjectsV2", "a/e/"),
        ("HeadObject", f"p/e/{_SOP}.dcm"),
        ("GetObject", f"p/e/{_SOP}.dcm"),
    ]


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_skips_a_location_of_one_object_without_asking_its_store(
    install_stores, dicomweb, s3, locations, read
):
    install_stores(_RANKED)
    s3.objects = {f"a/e/{_SOP}.dcm": _FILES[_SOP]}
    _located(locations, store="archive", key=f"a/e/{_SOP}.dcm")

    resp = _read(read)

    assert resp.status_code == 200
    assert s3.reads == []
    assert dicomweb.requests


def test_a_dicom_read_takes_the_pacs_location_of_the_highest_store_precedence(install_stores, dicomweb, locations):
    other = {**DCM4CHEE, "id": "other-pacs", "dicomweb_url": "http://other-pacs/rs"}
    install_stores({"default_upload_store": "minio", "stores": [MINIO, {**DCM4CHEE, "download_precedence": 1}, other]})
    _located(locations, store="other-pacs", study_uid="1.2", series_uid="1.2.3")  # newer, of a lower precedence

    _read("")

    assert [request["url"] for request in dicomweb.requests] == [_SERIES_URL]


def test_a_dicom_read_takes_the_newest_location_of_equal_precedence(dicomweb, locations):
    _located(locations, store="dcm4chee", study_uid="1.2", series_uid="1.2.9")

    _read("")

    assert [request["url"] for request in dicomweb.requests] == ["http://pacs/rs/studies/1.2/series/1.2.9"]


def test_a_dicom_read_of_an_entity_without_a_location_is_404(dicomweb, locations):
    locations.clear()

    resp = _read("instances")

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {ENTITY} has no location"})
