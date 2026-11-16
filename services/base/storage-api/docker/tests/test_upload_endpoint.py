import io
import json
import logging

import pytest
from app.main import app
from app.models import S3Coordinate
from app.services.backends.base import StorageBackend
from fastapi.testclient import TestClient


class _FakeS3Backend(StorageBackend):
    store_type = "s3"

    def __init__(self):
        self.captured = {}

    def store(self, target, files, access_token):
        materialised = [(name, bytes(content)) for name, content in files]
        self.captured = {
            "target": target,
            "token": access_token,
            "files": materialised,
        }
        prefix = target.key_prefix or ""
        return [S3Coordinate(bucket=target.bucket, key=f"{prefix}{name}") for name, _ in materialised]


def _descriptor(**kw) -> dict:
    return {"descriptor": json.dumps(kw)}


def test_upload_writes_files_and_returns_coordinates(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="proj", key_prefix="models/run-1/"),
        files=[("files", ("model.bin", b"weights", "application/octet-stream"))],
        headers={"x-forwarded-access-token": "tok-1"},
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "coordinates": [
            {
                "type": "s3",
                "bucket": "proj",
                "key": "models/run-1/model.bin",
                "region": None,
                "endpoint_url": None,
                "is_prefix": False,
            }
        ]
    }
    assert backend.captured["token"] == "tok-1"
    assert backend.captured["files"] == [("model.bin", b"weights")]
    assert backend.captured["target"].bucket == "proj"


def test_upload_forwards_unit_to_backend(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="proj", key_prefix="p/", unit="file"),
        files=[("files", ("report.txt", b"x", "application/octet-stream"))],
        headers={"x-forwarded-access-token": "tok"},
    )

    assert resp.status_code == 200
    assert backend.captured["target"].unit == "file"


def test_upload_forwards_bearer_token(monkeypatch) -> None:
    backend = _FakeS3Backend()
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: backend)
    client = TestClient(app)

    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
        headers={"Authorization": "Bearer tok-2"},
    )
    assert resp.status_code == 200
    assert backend.captured["token"] == "tok-2"


def test_upload_maps_storage_error_to_its_status(monkeypatch) -> None:
    # A backend StorageError (e.g. MinIO AccessDenied -> 403) must surface as
    # that 4xx, not as FastAPI's default 500.
    from app.services.backends.base import StorageError

    class _DenyingBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            raise StorageError(403, "Access Denied.")

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _DenyingBackend())
    client = TestClient(app)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
        headers={"x-forwarded-access-token": "tok"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Access Denied."


@pytest.mark.parametrize("status, logged", [(502, True), (403, False)])
def test_upload_logs_only_store_side_failures(monkeypatch, caplog, status, logged) -> None:
    from app.services.backends.base import StorageError

    class _FailingBackend(StorageBackend):
        store_type = "s3"

        def store(self, target, files, access_token):
            raise StorageError(status, "store failed")

    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: _FailingBackend())
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.WARNING, logger="app.api.v1"):
        resp = client.post(
            "/v1/upload",
            data=_descriptor(store="s3", bucket="b"),
            files=[("files", ("f.bin", b"x"))],
            headers={"x-forwarded-access-token": "tok"},
        )

    assert resp.status_code == status
    warnings = [r for r in caplog.records if r.name == "app.api.v1" and r.levelno == logging.WARNING]
    assert bool(warnings) is logged


def test_upload_rejects_unsupported_store(monkeypatch) -> None:
    monkeypatch.setattr("app.api.v1.get_backend", lambda store_type: None)
    client = TestClient(app)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="s3", bucket="b"),
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 400


def test_upload_rejects_invalid_descriptor() -> None:
    client = TestClient(app)
    # Unknown store discriminator -> validation error -> 422.
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="floppy", path="/dev/null"),
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 422

    # Not even JSON.
    resp = client.post(
        "/v1/upload",
        data={"descriptor": "not-json"},
        files=[("files", ("f.bin", b"x"))],
    )
    assert resp.status_code == 422


def _dicom(**attributes) -> bytes:
    pydicom = pytest.importorskip("pydicom")
    ds = pydicom.Dataset()
    ds.SOPClassUID = pydicom.uid.SecondaryCaptureImageStorage
    ds.SOPInstanceUID = "1.2.3.4.5"
    for keyword, value in attributes.items():
        setattr(ds, keyword, value)
    ds.file_meta = pydicom.dataset.FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


@pytest.mark.parametrize("store", ["s3", "pacs"])
def test_upload_without_token_is_401(monkeypatch, store) -> None:
    requests = pytest.importorskip("requests")
    sent: list = []
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: sent.append(args))
    if store == "s3":
        descriptor, content = _descriptor(store="s3", bucket="b", key_prefix="p/"), b"x"
    else:
        descriptor = _descriptor(store="pacs", pacs_id="http://pacs")
        content = _dicom(StudyInstanceUID="1.2.3", SeriesInstanceUID="1.2.3.4")

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/v1/upload", data=descriptor, files=[("files", ("f.dcm", content))])

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Missing access token"
    assert sent == []


@pytest.mark.parametrize("kind", ["not-dicom", "no-uids"])
def test_upload_rejects_non_dicom_for_pacs_with_400(kind) -> None:
    pytest.importorskip("pydicom")
    content = b"not dicom" if kind == "not-dicom" else _dicom()
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/v1/upload",
        data=_descriptor(store="pacs", pacs_id="http://pacs"),
        files=[("files", ("f.dcm", content))],
        headers={"x-forwarded-access-token": "tok"},
    )
    assert resp.status_code == 400
    assert "not a DICOM instance" in resp.json()["detail"]
