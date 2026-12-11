"""Tests for the project-runtime filesystem endpoints.

project-runtime is the only component that mounts the project-namespace
``workflow-data-pv-claim`` PVC, so it exposes the delete/usage operations that
workflow-api delegates to during run-data cleanup. These tests sandbox the
mount root at a tmp_path and exercise the contract workflow-api relies on.
"""

import io
import os
import tarfile
from pathlib import Path

import pytest
from app import main
from fastapi.testclient import TestClient


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(main, "WORKFLOW_DATA_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def client(root) -> TestClient:
    return TestClient(main.app)


def _seed(root: Path, sub_path: str, files: dict[str, bytes]) -> Path:
    target = root / sub_path
    target.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = target / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    return target


# ---- usage ----------------------------------------------------------------


def test_usage_missing_path(client):
    resp = client.post("/filesystem/usage", json={"sub_path": "run-x"})
    assert resp.status_code == 200
    assert resp.json() == {"exists": False, "empty": True, "size_bytes": 0}


def test_usage_reports_size_and_non_empty(client, root):
    _seed(root, "run-1", {"a/b.dcm": b"x" * 100, "c.bin": b"y" * 23})
    resp = client.post("/filesystem/usage", json={"sub_path": "run-1"})
    assert resp.status_code == 200
    assert resp.json() == {"exists": True, "empty": False, "size_bytes": 123}


def test_usage_empty_dir(client, root):
    (root / "run-empty").mkdir()
    resp = client.post("/filesystem/usage", json={"sub_path": "run-empty"})
    assert resp.json() == {"exists": True, "empty": True, "size_bytes": 0}


# ---- delete ---------------------------------------------------------------


def test_delete_existing_is_recursive(client, root):
    target = _seed(root, "run-2", {"deep/nested/file.dcm": b"z" * 10})
    resp = client.post("/filesystem/delete", json={"sub_path": "run-2"})
    assert resp.status_code == 200
    assert resp.json() == {"deleted": True}
    assert not target.exists()


def test_delete_missing_is_idempotent_noop(client):
    resp = client.post("/filesystem/delete", json={"sub_path": "never-existed"})
    assert resp.status_code == 200
    assert resp.json() == {"deleted": False}


def test_delete_does_not_touch_siblings(client, root):
    a = _seed(root, "run-a", {"f": b"1"})
    b = _seed(root, "run-b", {"f": b"2"})
    client.post("/filesystem/delete", json={"sub_path": "run-a"})
    assert not a.exists()
    assert b.exists()


def test_delete_refuses_volume_root(client):
    resp = client.post("/filesystem/delete", json={"sub_path": ""})
    assert resp.status_code == 400
    assert "root" in resp.json()["detail"].lower()


# ---- download -------------------------------------------------------------


def _tar_bytes(files: dict[str, bytes], **members) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        for name, (kind, linkname) in members.items():
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = linkname
            tar.addfile(info)
    return buffer.getvalue()


def _read_tar(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def test_download_streams_the_directory_as_tar(client, root):
    _seed(root, "run-1/produce/data", {"a.bin": b"alpha", "sub/b.bin": b"beta"})
    resp = client.post("/filesystem/download", json={"sub_path": "run-1/produce/data"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/x-tar"
    assert _read_tar(resp.content) == {"a.bin": b"alpha", "sub/b.bin": b"beta"}


def test_download_missing_directory_is_404(client):
    resp = client.post("/filesystem/download", json={"sub_path": "run-x/produce/data"})
    assert resp.status_code == 404


def test_download_refuses_volume_root(client, root):
    _seed(root, "run-1", {"f": b"1"})
    resp = client.post("/filesystem/download", json={"sub_path": ""})
    assert resp.status_code == 400
    assert "root" in resp.json()["detail"].lower()


def test_download_refuses_symlinks(client, root):
    source = _seed(root, "run-1/data", {"a.bin": b"alpha"})
    os.symlink("/etc/passwd", source / "link")
    resp = client.post("/filesystem/download", json={"sub_path": "run-1/data"})
    assert resp.status_code == 409
    assert "symlink" in resp.json()["detail"]


def test_download_does_not_follow_a_symlinked_path_out_of_the_volume(client, root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.txt").write_text("secret")
    os.symlink(outside, root / "escape")
    resp = client.post("/filesystem/download", json={"sub_path": "escape"})
    assert resp.status_code == 400


# ---- upload ---------------------------------------------------------------


def _upload(client, sub_path: str, body: bytes, **params):
    return client.put("/filesystem/upload", params={"sub_path": sub_path, **params}, content=body)


def test_upload_creates_the_directory_and_unpacks(client, root):
    resp = _upload(client, "run-1/checksum/result", _tar_bytes({"checksums.txt": b"abc", "sub/x.txt": b"x"}))
    assert resp.status_code == 200
    assert resp.json() == {"files": 2}
    assert (root / "run-1/checksum/result/checksums.txt").read_bytes() == b"abc"
    assert (root / "run-1/checksum/result/sub/x.txt").read_bytes() == b"x"


def test_upload_merges_into_an_existing_directory(client, root):
    _seed(root, "run-1/result", {"keep.txt": b"keep", "replace.txt": b"old"})
    _upload(client, "run-1/result", _tar_bytes({"replace.txt": b"new", "added.txt": b"added"}))
    assert (root / "run-1/result/keep.txt").read_bytes() == b"keep"
    assert (root / "run-1/result/replace.txt").read_bytes() == b"new"
    assert (root / "run-1/result/added.txt").read_bytes() == b"added"


def test_upload_and_download_roundtrip(client, root):
    _seed(root, "run-1/in", {"a.bin": os.urandom(2 * 1024 * 1024), "d/e.bin": b"e"})
    data = client.post("/filesystem/download", json={"sub_path": "run-1/in"}).content
    assert _upload(client, "run-2/out", data).json() == {"files": 2}
    assert _read_tar(client.post("/filesystem/download", json={"sub_path": "run-2/out"}).content) == _read_tar(data)


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/escape.txt", "a/../../escape.txt"])
def test_upload_rejects_members_that_escape_and_writes_nothing(client, root, name):
    resp = _upload(client, "run-1/result", _tar_bytes({"ok.txt": b"ok", name: b"evil"}))
    assert resp.status_code == 400
    assert "escapes" in resp.json()["detail"]
    assert not (root / "run-1/result/ok.txt").exists()
    assert not (root / "escape.txt").exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE])
def test_upload_rejects_links_and_devices(client, root, kind):
    resp = _upload(client, "run-1/result", _tar_bytes({}, special=(kind, "/etc/passwd")))
    assert resp.status_code == 400
    assert not (root / "run-1/result/special").exists()


def test_upload_rejects_something_that_is_not_a_tar(client, root):
    resp = _upload(client, "run-1/result", b"this is not a tar archive" * 100)
    assert resp.status_code == 400


def test_upload_size_limit(client, root, monkeypatch):
    monkeypatch.setattr(main, "MAX_TRANSFER_BYTES", 1024)
    resp = _upload(client, "run-1/result", _tar_bytes({"big.bin": b"x" * 4096}))
    assert resp.status_code == 413
    assert not (root / "run-1/result/big.bin").exists()


def test_upload_refuses_volume_root_and_files(client, root):
    assert _upload(client, "", _tar_bytes({"a": b"1"})).status_code == 400
    (root / "a-file").write_text("x")
    assert _upload(client, "a-file", _tar_bytes({"a": b"1"})).status_code == 409


def test_upload_refuses_the_upload_area(client, root):
    assert _upload(client, ".upload-tmp/run-1", _tar_bytes({"a": b"1"})).status_code == 400


def test_upload_that_fails_to_unpack_leaves_the_target_untouched(client, root):
    _seed(root, "run-1/result", {"keep.txt": b"keep"})
    resp = _upload(client, "run-1/result", _tar_bytes({"new.txt": b"new", "a": b"file", "a/b": b"nested"}))
    assert resp.status_code == 500
    assert "failed" in resp.json()["detail"]
    assert sorted(p.name for p in (root / "run-1/result").iterdir()) == ["keep.txt"]
    assert list((root / ".upload-tmp").iterdir()) == []


def test_upload_that_fails_to_unpack_does_not_create_the_target(client, root, monkeypatch):
    def fail(archive, target, max_bytes):
        target.mkdir(parents=True)
        (target / "partial.txt").write_bytes(b"partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(main, "safe_extract", fail)
    resp = _upload(client, "run-1/result", _tar_bytes({"a": b"1"}))
    assert resp.status_code == 500
    assert "No space left on device" in resp.json()["detail"]
    assert not (root / "run-1/result").exists()
    assert list((root / ".upload-tmp").iterdir()) == []


def test_upload_conflicting_with_the_target_writes_nothing(client, root):
    _seed(root, "run-1/result", {"a": b"file"})
    resp = _upload(client, "run-1/result", _tar_bytes({"new.txt": b"new", "a/b": b"nested"}))
    assert resp.status_code == 409
    assert not (root / "run-1/result/new.txt").exists()
    assert (root / "run-1/result/a").read_bytes() == b"file"


def test_upload_does_not_write_through_a_symlink_in_the_target(client, root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    target = _seed(root, "run-1/result", {})
    os.symlink(outside, target / "sub")
    resp = _upload(client, "run-1/result", _tar_bytes({"sub/x.txt": b"x"}))
    assert resp.status_code == 409
    assert list(outside.iterdir()) == []


# ---- guards ---------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ["/filesystem/delete", "/filesystem/usage"])
@pytest.mark.parametrize("bad", ["../escape", "a/../../etc", "/etc/passwd"])
def test_path_traversal_rejected(client, endpoint, bad):
    resp = client.post(endpoint, json={"sub_path": bad})
    assert resp.status_code == 422  # blocked by the sub_path validator


@pytest.mark.parametrize("endpoint", ["/filesystem/delete", "/filesystem/usage", "/filesystem/download"])
def test_unsupported_claim_name_rejected(client, endpoint):
    resp = client.post(endpoint, json={"sub_path": "run-1", "claim_name": "some-other-pvc"})
    assert resp.status_code == 400


@pytest.mark.parametrize("bad", ["../escape", "a/../../etc", "/etc/passwd"])
def test_upload_path_traversal_rejected(client, bad):
    resp = _upload(client, bad, _tar_bytes({"a": b"1"}))
    assert resp.status_code == 422


def test_upload_unsupported_claim_name_rejected(client):
    resp = _upload(client, "run-1", _tar_bytes({"a": b"1"}), claim_name="some-other-pvc")
    assert resp.status_code == 400
