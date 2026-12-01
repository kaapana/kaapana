"""The DICOM reads of an entity's series, against a PACS store whose DICOMweb endpoint answers from canned bodies."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
import requests
from app.api.v1.dicom import retrieve_dicom_series
from app.main import app
from conftest import DCM4CHEE, ENTITY, MINIO, PROJECT, ListSession
from fastapi.testclient import TestClient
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
_RETRIEVES = {
    f"instances/{_SOP}/frames/1,3": f"{_INSTANCE_URL}/frames/1,3",
    f"instances/{_SOP}/bulkdata/00400275/0/7FE00010": f"{_INSTANCE_URL}/bulkdata/00400275/0/7FE00010",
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
        ((200, "text/plain", requests.ConnectionError("refused")), 502, "DICOMweb endpoint unreachable"),
    ],
    ids=["404", "204", "empty", "206", "5xx", "not-json", "not-a-list", "not-datasets", "unreachable"],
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


@pytest.mark.parametrize("read, url", _RETRIEVES.items(), ids=["frames", "bulkdata", "instance", "series"])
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
@pytest.mark.parametrize("read, url", _RETRIEVES.items(), ids=["frames", "bulkdata", "instance", "series"])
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


def test_a_retrieve_answers_before_reading_and_passes_each_chunk_on_as_read(dicomweb, stores):
    raw = _Raw(b"--B\r\n", b"instance", b"\r\n--B--\r\n")
    dicomweb.answers[_SERIES_URL] = (200, _MULTIPART, raw)

    async def scenario():
        response = await retrieve_dicom_series(UUID(ENTITY), None, admin_access(), ListSession(), stores)
        answered = raw.reads
        return answered, [chunk async for chunk in response.body_iterator]

    answered, chunks = asyncio.run(scenario())

    assert answered == 0
    assert chunks == [b"--B\r\n", b"instance", b"\r\n--B--\r\n"]
    assert [session.closed for session in dicomweb.sessions] == [True]


def test_a_retrieve_closes_the_pacs_answer_when_the_client_leaves(dicomweb):
    raw = _Raw(*[b"x" * 1024] * 1000)
    dicomweb.answers[_SERIES_URL] = (200, _MULTIPART, raw)
    left = asyncio.Event()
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
        if message["type"] == "http.response.body" and message.get("body"):
            left.set()

    asyncio.run(app(scope, receive, send))

    assert raw.closed and raw.pieces
    assert [session.closed for session in dicomweb.sessions] == [True]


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
]


@pytest.mark.parametrize("read", _INVALID)
def test_an_invalid_uid_frame_list_or_bulk_data_path_is_400_before_anything_is_asked(dicomweb, data_api, read):
    resp = _read(read)

    assert resp.status_code == 400
    assert (data_api.requests, dicomweb.requests) == ([], [])


def test_a_uid_of_64_characters_and_frame_numbers_of_9_digits_are_asked_for(dicomweb):
    _read(f"instances/{_LONGEST_UID}/frames/999999999,1")

    assert [request["url"] for request in dicomweb.requests] == [
        f"{_SERIES_URL}/instances/{_LONGEST_UID}/frames/999999999,1"
    ]


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_of_an_entity_data_api_does_not_return_is_404_without_a_pacs_request(dicomweb, read):
    entity_id = str(uuid4())

    resp = _client().get(_url(read, entity_id), headers=headers(token(read=[PROJECT])))

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {entity_id} not found"})
    assert dicomweb.requests == []


@pytest.mark.parametrize(
    "rights, status",
    [({"read": [PROJECT]}, 200), ({"write": [PROJECT]}, 403), ({"read": [str(uuid4())]}, 403)],
    ids=["reader", "writer_only", "reader_elsewhere"],
)
@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_needs_data_read_in_the_entity_project(dicomweb, read, rights, status):
    resp = _read(read, TestClient(app, headers=headers(token("caller", **rights))))

    assert resp.status_code == status
    if status == 403:
        assert resp.json() == {"detail": f"DATA_READ is not granted in project {PROJECT}"}
        assert dicomweb.requests == []


@pytest.mark.parametrize("read", _READS)
def test_a_dicom_read_of_an_entity_only_in_s3_stores_is_501(dicomweb, locations, read):
    locations.clear()
    _located(locations)

    resp = _read(read)

    assert (resp.status_code, resp.json()) == (
        501,
        {"detail": "DICOM reads from a store of type 's3' are not supported yet"},
    )
    assert dicomweb.requests == []


def test_a_dicom_read_skips_a_location_first_in_download_order_whose_store_has_no_dicom_reads(
    install_stores, dicomweb, locations
):
    install_stores({"default_upload_store": "minio", "stores": [{**MINIO, "download_precedence": 10}, DCM4CHEE]})
    _located(locations)

    resp = _read("")

    assert resp.status_code == 200
    assert [request["url"] for request in dicomweb.requests] == [_SERIES_URL]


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
