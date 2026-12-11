"""The remote runner's ProjectRuntimeChannelStore against the real project-runtime app.

The runner tests in lib/task_api use a stand-in for this service; this keeps the stand-in honest.
"""

import os

import httpx
import pytest
from app import main
from fastapi.testclient import TestClient
from kubernetes import client as k8sclient
from task_api.processing_container import task_models
from task_api.runners.ChannelStore import ProjectRuntimeChannelStore
from task_api.runners.errors import RemoteComputeError


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "WORKFLOW_DATA_DIR", tmp_path / "volume")
    (tmp_path / "volume").mkdir()
    return tmp_path / "volume"


@pytest.fixture
def store(root):
    client = TestClient(main.app)

    def forward(request: httpx.Request) -> httpx.Response:
        response = client.request(request.method, str(request.url), headers=request.headers, content=request.content)
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    return ProjectRuntimeChannelStore("admin", transport=httpx.MockTransport(forward))


def channel(sub_path, name="data"):
    return task_models.IOChannel(
        name=name,
        mounted_path="/in",
        sub_path=sub_path,
        volume_source=k8sclient.V1Volume(
            name="workflow-data",
            persistent_volume_claim=k8sclient.V1PersistentVolumeClaimVolumeSource(claim_name="workflow-data-pv-claim"),
        ),
    )


def test_pack_returns_the_files_of_the_channel(store, root, tmp_path):
    (root / "run-1/produce/data/sub").mkdir(parents=True)
    (root / "run-1/produce/data/a.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    (root / "run-1/produce/data/sub/b.bin").write_bytes(b"beta")
    packed = store.pack(channel("run-1/produce/data"), workdir=tmp_path)
    try:
        assert packed.file_count == 2
        assert packed.size_bytes > 2 * 1024 * 1024
    finally:
        packed.cleanup()


def test_put_and_put_file_write_into_the_volume(store, root, tmp_path):
    verified = tmp_path / "verified"
    (verified / "sub").mkdir(parents=True)
    (verified / "checksums.txt").write_text("abc")
    (verified / "sub" / "x.txt").write_text("x")

    store.put(channel("run-1/checksum/result", "result"), verified)
    store.put_file(channel("run-1/checksum/result", "result"), "remote_manifest.json", b"{}")

    assert (root / "run-1/checksum/result/checksums.txt").read_text() == "abc"
    assert (root / "run-1/checksum/result/sub/x.txt").read_text() == "x"
    assert (root / "run-1/checksum/remote_manifest.json").read_bytes() == b"{}"


def test_missing_channel_directory(store, tmp_path):
    with pytest.raises(FileNotFoundError):
        store.pack(channel("run-1/produce/data"), workdir=tmp_path)


def test_channel_with_a_symlink_is_refused(store, root, tmp_path):
    (root / "run-1/data").mkdir(parents=True)
    os.symlink("/etc/passwd", root / "run-1/data/link")
    with pytest.raises(RemoteComputeError, match="HTTP 409") as error:
        store.pack(channel("run-1/data"), workdir=tmp_path)
    assert "symlink" in str(error.value)
    assert list(tmp_path.glob("*.tar")) == []


def test_upload_over_the_size_limit(store, root, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "MAX_TRANSFER_BYTES", 1024)
    verified = tmp_path / "verified"
    verified.mkdir()
    (verified / "big.bin").write_bytes(b"x" * 8192)
    with pytest.raises(RemoteComputeError, match="HTTP 413"):
        store.put(channel("run-1/result", "result"), verified)
    assert not (root / "run-1/result/big.bin").exists()
