import io
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from app.main import app
from app.services.backends.base import StorageError
from conftest import DCM4CHEE, ENTITY, MINIO
from fastapi.testclient import TestClient
from test_backends import _FakeSession, _series_listing, _wado
from tokens import admin_headers, token

pytestmark = pytest.mark.usefixtures("stores", "data_api", "locations")

_NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
_FOLDER = {"key": "p/e/", "is_prefix": True}


def _located(locations, entity_id=ENTITY, store="minio", age=0, **locator) -> str:
    """Record a location of the entity, ``age`` minutes old, and return its id; record the oldest first."""
    row = SimpleNamespace(
        id=uuid4(),
        entity_id=UUID(entity_id),
        store_id=store,
        locator=locator or _FOLDER,
        created_at=_NOW - timedelta(minutes=age),
    )
    locations.append(row)
    return str(row.id)


def _client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False, headers=admin_headers())


def _url(location: str, endpoint: str, entity_id: str = ENTITY) -> str:
    return f"/v1/entities/{entity_id}/locations/{location}/{endpoint}"


def _store_reads(stores) -> list:
    """The minio backend's reads, by method name, in call order."""
    reads: list = []
    backend = stores.backends["minio"]
    for name in ("list_files", "open_file", "fetch"):
        method = getattr(backend, name)
        setattr(backend, name, lambda *args, name=name, method=method: reads.append(name) or method(*args))
    return reads


def _ranked(install_stores):
    """The registry's stores and an S3 store ``archive`` of download precedence 10."""
    return install_stores(
        {
            "default_upload_store": "minio",
            "stores": [MINIO, DCM4CHEE, {**MINIO, "id": "archive", "download_precedence": 10}],
        }
    )


def test_locations_are_listed_in_download_order_with_their_store_type_and_precedence(install_stores, locations):
    _ranked(install_stores)
    retired = _located(locations, store="retired", age=40, key="r/e/")
    old = _located(locations, age=30, key="p/e/old.bin")
    series = _located(locations, store="dcm4chee", age=20, study_uid="1.2", series_uid="1.2.3")
    archive = _located(locations, store="archive", age=10, key="a/e/", is_prefix=True)
    new = _located(locations, age=0)

    resp = _client().get(f"/v1/entities/{ENTITY}/locations")

    assert resp.status_code == 200
    listed = resp.json()
    assert [(item["id"], item["type"], item["download_precedence"]) for item in listed] == [
        (archive, "s3", 10),
        (new, "s3", 0),
        (series, "pacs", 0),
        (old, "s3", 0),
        (retired, None, None),  # its store is no longer in the registry
    ]
    assert listed[0] == {
        "id": archive,
        "store": "archive",
        "locator": {"key": "a/e/", "is_prefix": True},
        "type": "s3",
        "download_precedence": 10,
        "created_at": "2026-11-28T11:50:00Z",
    }


def test_files_of_a_folder_location_are_its_objects_with_their_sizes(s3, locations):
    s3.objects = {"p/e/a.json": b"{}", "p/e/sub/b.bin": b"BBB", "p/other/c": b"c"}
    location = _located(locations)

    resp = _client().get(_url(location, "files"))

    assert (resp.status_code, resp.json()) == (
        200,
        [{"path": "a.json", "size": 2, "readable": True}, {"path": "sub/b.bin", "size": 3, "readable": True}],
    )


def test_a_file_whose_path_the_archive_refuses_is_listed_unreadable_and_not_served(s3, locations):
    s3.objects = {"p/e/../../../oauth2/sign_out.json": b"{}", "p/e/C:x.txt": b"c", "p/e/sub/ok.txt": b"o"}
    location = _located(locations)

    listed = _client().get(_url(location, "files"))
    refused = _client().get(_url(location, "files/%2E%2E/%2E%2E/%2E%2E/oauth2/sign_out.json"))

    assert listed.json() == [
        {"path": "../../../oauth2/sign_out.json", "size": 2, "readable": False},
        {"path": "C:x.txt", "size": 1, "readable": True},
        {"path": "sub/ok.txt", "size": 1, "readable": True},
    ]
    assert refused.status_code == 400


def test_an_object_whose_name_the_archive_refuses_is_listed_unreadable(s3, locations):
    s3.objects = {"p/e/../../x.json": b"{}"}
    location = _located(locations, key="p/e/../../x.json", is_prefix=False)

    resp = _client().get(_url(location, "files"))

    assert resp.json() == [{"path": "../../x.json", "size": 2, "readable": False}]


def test_files_of_a_pacs_location_are_its_instances_without_sizes(monkeypatch, locations):
    import requests

    requested: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_series_listing(["1.2.3.1"], requested)))
    location = _located(locations, store="dcm4chee", study_uid="1.2", series_uid="1.2.3")

    resp = _client().get(_url(location, "files"))

    assert (resp.status_code, resp.json()) == (200, [{"path": "1.2.3.1.dcm", "size": None, "readable": True}])
    assert set(requested) == {"http://pacs/rs/studies/1.2/series/1.2.3/instances"}


_ENDPOINTS = ["files", "files/a.json", "download"]


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_a_location_of_another_entity_is_404_without_a_store_read(stores, s3, data_api, locations, endpoint):
    s3.objects = {"p/o/a.json": b"{}"}
    location = _located(locations, data_api.add(), key="p/o/", is_prefix=True)
    reads = _store_reads(stores)

    resp = _client().get(_url(location, endpoint))

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Location {location} not found"})
    assert reads == []


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_an_unknown_location_is_404(endpoint):
    location = str(uuid4())

    resp = _client().get(_url(location, endpoint))

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Location {location} not found"})


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_the_location_of_an_unknown_entity_is_404_without_a_store_read(stores, locations, endpoint):
    entity_id = str(uuid4())
    location = _located(locations, entity_id)
    reads = _store_reads(stores)

    resp = _client().get(_url(location, endpoint, entity_id))

    assert (resp.status_code, resp.json()) == (404, {"detail": f"Entity {entity_id} not found"})
    assert reads == []


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_the_entity_is_looked_up_with_the_caller_token(s3, data_api, locations, endpoint):
    s3.objects = {"p/e/a.json": b"{}"}
    location = _located(locations)

    sent = token(admin=True)
    resp = TestClient(app).get(_url(location, endpoint), headers={"x-forwarded-access-token": sent})

    assert resp.status_code == 200
    [lookup] = data_api.requests
    assert lookup.headers.get("x-forwarded-access-token") == sent


@pytest.mark.parametrize("endpoint", _ENDPOINTS)
def test_a_location_in_a_store_no_longer_configured_is_500(locations, endpoint):
    location = _located(locations, store="retired")

    resp = _client().get(_url(location, endpoint))

    assert (resp.status_code, resp.json()) == (500, {"detail": "Store 'retired' of a location is not configured"})


@pytest.mark.parametrize(
    "endpoint, method", [("files", "list_files"), ("files/a.json", "open_file"), ("download", "fetch")]
)
@pytest.mark.parametrize("status", [404, 502])
def test_a_store_failure_keeps_its_status(stores, locations, endpoint, method, status):
    def fail(*args):
        raise StorageError(status, "store refused")

    setattr(stores.backends["minio"], method, fail)
    location = _located(locations)

    resp = _client().get(_url(location, endpoint))

    assert (resp.status_code, resp.json()) == (status, {"detail": "store refused"})


def test_a_file_is_streamed_as_an_attachment_never_inline(s3, locations):
    page = b"<html><script>alert(document.cookie)</script></html>"
    s3.objects = {"p/e/page.html": page}
    location = _located(locations)

    resp = _client().get(_url(location, "files/page.html"))

    assert (resp.status_code, resp.content) == (200, page)
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers["content-disposition"] == 'attachment; filename="page.html"'
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-length"] == str(len(page))
    assert set(s3.closed) == {"p/e/page.html"}  # the GET is released


@pytest.mark.parametrize(
    "path, disposition",
    [
        ("sub/report.txt", 'attachment; filename="report.txt"'),
        ("sub/bericht ü.txt", "attachment; filename*=utf-8''bericht%20%C3%BC.txt"),
        ('q"uote;x.txt', "attachment; filename*=utf-8''q%22uote%3Bx.txt"),
    ],
)
def test_a_file_is_named_by_its_basename_percent_encoded_unless_plain(s3, locations, path, disposition):
    s3.objects = {f"p/e/{path}": b"x"}
    location = _located(locations)

    resp = _client().get(_url(location, f"files/{quote(path)}"))

    assert (resp.status_code, resp.headers["content-disposition"]) == (200, disposition)


@pytest.mark.parametrize(
    "path", ["back\\slash", "report:final.txt", "C:x.txt", "\\lead.txt", "a..b/..c", "with space.dcm"]
)
def test_a_file_whose_name_the_archive_takes_is_served(s3, locations, path):
    s3.objects = {f"p/e/{path}": b"x"}
    location = _located(locations)

    resp = _client().get(_url(location, f"files/{quote(path)}"))

    assert (resp.status_code, resp.content) == (200, b"x")


# Percent-encoded as sent: a client would drop literal dot segments, the server decodes these into the path.
@pytest.mark.parametrize(
    "sent",
    [
        "%2E%2E/o/x",
        "..%2Fo%2Fx",
        "sub/%2E%2E/%2E%2E/o/x",
        "%2E%2E%5Co%5Cx",
        "sub%5C..%5C..%5Co%5Cx",
        "%2Fp%2Fo%2Fx",
        "a//x",
        "%2E/x",
        "sub/",
        "",
        "a%00b",
    ],
)
def test_a_file_path_that_could_leave_the_location_is_400_without_a_store_read(stores, s3, locations, sent):
    s3.objects = {"p/o/x": b"another entity's"}
    location = _located(locations)
    reads = _store_reads(stores)

    resp = _client().get(_url(location, f"files/{sent}"))

    assert resp.status_code == 400
    assert reads == []


@pytest.mark.parametrize(
    "locator, path",
    [(_FOLDER, "missing.txt"), ({"key": "p/e/a.txt", "is_prefix": False}, "b.txt")],
    ids=["missing", "other-object"],
)
def test_a_file_the_location_does_not_have_is_404(s3, locations, locator, path):
    s3.objects = {"p/e/a.txt": b"a", "p/e/b.txt": b"b"}
    location = _located(locations, **locator)

    assert _client().get(_url(location, f"files/{path}")).status_code == 404


def test_a_file_of_a_pacs_location_is_its_instance_retrieved_from_the_series(monkeypatch, locations):
    import requests

    requested: list = []
    monkeypatch.setattr(requests, "Session", lambda: _FakeSession(_wado(b"dicom", requested)))
    location = _located(locations, store="dcm4chee", study_uid="1.2", series_uid="1.2.3")

    resp = _client().get(_url(location, "files/1.2.3.4.dcm"))

    assert (resp.status_code, resp.content) == (200, b"dicom")
    assert resp.headers["content-disposition"] == 'attachment; filename="1.2.3.4.dcm"'
    assert requested == ["http://pacs/rs/studies/1.2/series/1.2.3/instances/1.2.3.4"]


def _members(resp, format: str) -> dict:
    if format == "zip":
        archive = zipfile.ZipFile(io.BytesIO(resp.content))
        return {name: archive.read(name) for name in archive.namelist()}
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r") as tar:
        return {name: tar.extractfile(name).read() for name in tar.getnames()}


@pytest.mark.parametrize("format", [None, "zip", "tar"])
def test_a_location_is_downloaded_as_an_archive_of_its_own_files(install_stores, s3, locations, format):
    _ranked(install_stores)
    s3.objects = {"p/e/a.json": b"{}", "p/e/sub/b.bin": b"BBB", "a/e/top.bin": b"top"}
    _located(locations, store="archive", age=10, key="a/e/", is_prefix=True)  # what the main download would take
    location = _located(locations)

    resp = _client().get(_url(location, "download"), params={} if format is None else {"format": format})

    suffix = format or "zip"
    assert resp.status_code == 200
    assert resp.headers["content-type"] == {"zip": "application/zip", "tar": "application/x-tar"}[suffix]
    assert resp.headers["content-disposition"] == f"attachment; filename={ENTITY}.{suffix}"
    assert _members(resp, suffix) == {f"{ENTITY}/a.json": b"{}", f"{ENTITY}/sub/b.bin": b"BBB"}


def test_a_location_download_refuses_an_unsafe_member_name(s3, locations):
    s3.objects = {"p/e/../evil": b"x"}
    location = _located(locations)

    resp = _client().get(_url(location, "download"))

    assert (resp.status_code, resp.json()) == (400, {"detail": f"Unsafe archive member name '{ENTITY}/../evil'"})
