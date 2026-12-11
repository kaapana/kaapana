import tarfile

import httpx
import pytest
from kubernetes import client as k8sclient
from task_api.processing_container import task_models
from task_api.runners.ChannelStore import LocalChannelStore, ProjectRuntimeChannelStore
from task_api.runners.errors import RemoteComputeError

from .fake_project_runtime import FakeProjectRuntime


def pvc_channel(sub_path="run-1/produce/data", claim="workflow-data-pv-claim", name="data"):
    return task_models.IOChannel(
        name=name,
        mounted_path="/in",
        sub_path=sub_path,
        volume_source=k8sclient.V1Volume(
            name="workflow-data",
            persistent_volume_claim=k8sclient.V1PersistentVolumeClaimVolumeSource(claim_name=claim),
        ),
    )


def host_path_channel(root, sub_path, name="data"):
    return task_models.IOChannel(
        name=name, mounted_path="/in", sub_path=sub_path, volume_source=task_models.HostPathVolume(host_path=str(root))
    )


def test_local_path_resolves_host_paths(tmp_path):
    channel = host_path_channel(tmp_path, "run-1/upstream/data")
    assert LocalChannelStore().local_path(channel) == tmp_path / "run-1/upstream/data"


def test_local_store_never_opens_a_volume_claim():
    with pytest.raises(ValueError, match="only host paths"):
        LocalChannelStore().local_path(pvc_channel())


def test_local_store_roundtrip(tmp_path):
    store = LocalChannelStore()
    source = tmp_path / "verified"
    (source / "sub").mkdir(parents=True)
    (source / "empty").mkdir()
    (source / "a.txt").write_text("alpha")
    (source / "sub" / "b.txt").write_text("beta")

    channel = host_path_channel(tmp_path / "volume", "run-1/checksum/result", name="result")
    store.put(channel, source)
    store.put_file(channel, "remote_manifest.json", b"{}")

    assert (tmp_path / "volume/run-1/checksum/result/sub/b.txt").read_text() == "beta"
    assert (tmp_path / "volume/run-1/checksum/result/empty").is_dir()
    assert (tmp_path / "volume/run-1/checksum/remote_manifest.json").read_bytes() == b"{}"
    packed = store.pack(channel, workdir=tmp_path)
    try:
        assert packed.file_count == 2
    finally:
        packed.cleanup()


def project_store(tmp_path):
    runtime = FakeProjectRuntime(tmp_path / "project-volume")
    return runtime, ProjectRuntimeChannelStore("kaapana-project-admin", transport=runtime.transport)


def test_project_store_reads_and_writes_the_project_volume(tmp_path):
    runtime, store = project_store(tmp_path)
    (runtime.root / "run-1/produce/data/sub").mkdir(parents=True)
    (runtime.root / "run-1/produce/data/a.txt").write_text("alpha")
    (runtime.root / "run-1/produce/data/sub/b.txt").write_text("beta")

    packed = store.pack(pvc_channel(), workdir=tmp_path)
    try:
        assert packed.file_count == 2
        with tarfile.open(packed.path) as tar:
            assert sorted(m.name for m in tar.getmembers() if m.isfile()) == ["a.txt", "sub/b.txt"]
    finally:
        packed.cleanup()

    result = tmp_path / "verified"
    result.mkdir()
    (result / "checksums.txt").write_text("abc")
    channel = pvc_channel("run-1/checksum/result", name="result")
    store.put(channel, result)
    store.put_file(channel, "remote_manifest.json", b'{"job": 1}')
    assert (runtime.root / "run-1/checksum/result/checksums.txt").read_text() == "abc"
    assert (runtime.root / "run-1/checksum/remote_manifest.json").read_bytes() == b'{"job": 1}'


def test_project_store_uses_the_claim_and_url_of_the_channel(tmp_path):
    runtime, store = project_store(tmp_path)
    (runtime.root / "run-1/produce/data").mkdir(parents=True)
    store.pack(pvc_channel(), workdir=tmp_path).cleanup()
    request = runtime.requests[0]
    assert request.url.host == "project-runtime-service.kaapana-project-admin.svc"
    assert request.url.path == "/filesystem/download"
    assert b'"claim_name":"workflow-data-pv-claim"' in request.content.replace(b" ", b"")


def test_missing_channel_directory_is_file_not_found(tmp_path):
    _, store = project_store(tmp_path)
    with pytest.raises(FileNotFoundError, match="run-1/produce/data"):
        store.pack(pvc_channel(), workdir=tmp_path)
    assert list(tmp_path.glob("*.tar")) == []


def test_rejected_upload_is_reported(tmp_path):
    runtime = FakeProjectRuntime(tmp_path / "project-volume")
    store = ProjectRuntimeChannelStore(
        "ns",
        transport=httpx.MockTransport(lambda request: httpx.Response(413, json={"detail": "Upload exceeds 10 bytes"})),
    )
    (tmp_path / "verified").mkdir()
    (tmp_path / "verified" / "a.txt").write_text("x")
    with pytest.raises(RemoteComputeError, match="HTTP 413: Upload exceeds") as error:
        store.put(pvc_channel(), tmp_path / "verified")
    assert error.value.status_code == 413
    assert not runtime.root.exists()


def test_unreachable_project_runtime_is_a_remote_compute_error(tmp_path):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    store = ProjectRuntimeChannelStore("kaapana-project-admin", transport=httpx.MockTransport(refuse))
    with pytest.raises(RemoteComputeError, match="unreachable"):
        store.pack(pvc_channel(), workdir=tmp_path)
    assert list(tmp_path.glob("*.tar")) == []


def test_truncated_download_is_reported_and_cleaned_up(tmp_path):
    store = ProjectRuntimeChannelStore(
        "ns", transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"not a tar"))
    )
    with pytest.raises(RemoteComputeError, match="not a valid archive"):
        store.pack(pvc_channel(), workdir=tmp_path)
    assert list(tmp_path.glob("*.tar")) == []


def test_only_persistent_volume_claims_with_a_sub_path_are_supported(tmp_path):
    _, store = project_store(tmp_path)
    host_path = task_models.IOChannel(
        name="data",
        mounted_path="/in",
        volume_source=task_models.HostPathVolume(host_path="/somewhere"),
    )
    with pytest.raises(ValueError, match="persistent volume claims"):
        store.pack(host_path, workdir=tmp_path)
    with pytest.raises(ValueError, match="no directory of its own"):
        store.put_file(pvc_channel("data"), "x", b"")
