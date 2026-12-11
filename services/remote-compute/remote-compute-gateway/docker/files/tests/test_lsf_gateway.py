import hashlib
import io
import json
import tarfile
import time

import pytest
from app.main import create_app
from app.providers.lsf import LsfProvider
from app.providers.ssh import SshTransport
from conftest import AUTH, SSH_CONFIG, LoopbackSsh, make_config, make_fake_lsf, make_spec, refresh, sha256, stage
from fastapi.testclient import TestClient

CHECKSUM = [
    "sh",
    "-c",
    "cd /home/checksum/data && find . -type f | sort | xargs sha256sum > /home/checksum/result/checksums.txt"
    " && echo hashed $(wc -l < /home/checksum/result/checksums.txt) files",
]
FILES = {"a.txt": b"alpha", "sub/b.txt": b"beta", "sub/deeper/c.bin": bytes(range(256)) * 40}


@pytest.fixture
def lsf_gateway(tmp_path):
    """
    The gateway over HTTP with the lsf provider, talking to the fake LSF through (loopback) ssh.
    """

    def build(profiles=None, **settings):
        lsf = make_fake_lsf(tmp_path / "cluster", **settings)
        extra = {"profiles": profiles} if profiles else {}
        config = make_config(tmp_path, backend_id="lsf", provider={"type": "lsf", "lsf": lsf.model_dump()}, **extra)
        provider = LsfProvider(config.provider.lsf, runner=LoopbackSsh(), ssh=SshTransport(SSH_CONFIG))
        return TestClient(create_app(config=config, provider=provider)), config

    return build


def submit(client, spec, key="run-1-checksum"):
    return client.post("/v1/jobs", content=json.dumps(spec), headers={**AUTH, "Idempotency-Key": key})


def wait(client, job_id, states=("SUCCEEDED", "FAILED", "CANCELED"), timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while True:
        refresh(client)
        status = client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
        if status["state"] in states or time.monotonic() > deadline:
            return status
        time.sleep(0.1)


def read_logs(client, job_id):
    text, cursor = "", None
    for _ in range(200):
        params = {"cursor": cursor} if cursor else {}
        refresh(client)
        chunk = client.get(f"/v1/jobs/{job_id}/logs", headers=AUTH, params=params).json()
        text += chunk["data"]
        cursor = chunk["next_cursor"]
        if chunk["eof"]:
            return text
    raise AssertionError("logs never reached eof")


def test_data_round_trip(lsf_gateway):
    client, config = lsf_gateway()
    assert client.get("/health").json()["provider"] == "reachable"

    staging_id = stage(client, FILES)
    created = submit(client, make_spec(staging_id, command=CHECKSUM, backend_id="lsf"))
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    assert created.json()["external_job_id"].startswith("kc-")

    status = wait(client, job_id)
    assert status["state"] == "SUCCEEDED" and status["exit_code"] == 0, status

    manifest = client.get(f"/v1/jobs/{job_id}/manifest", headers=AUTH).json()
    [output] = manifest["outputs"]
    assert output["channel"] == "result" and output["file_count"] == 1

    archive = client.get(f"/v1/jobs/{job_id}/outputs/result", headers=AUTH)
    assert archive.headers["X-Content-SHA256"] == output["sha256"] == sha256(archive.content)
    with tarfile.open(fileobj=io.BytesIO(archive.content)) as tar:
        lines = tar.extractfile("checksums.txt").read().decode().splitlines()
    expected = [f"{hashlib.sha256(FILES[name]).hexdigest()}  ./{name}" for name in sorted(FILES)]
    assert lines == expected

    assert "hashed 3 files" in read_logs(client, job_id)

    job_dir = config.data_dir.parent / "cluster" / "jobs" / output_job_name(created)
    assert job_dir.is_dir()
    assert client.delete(f"/v1/staging/{staging_id}", headers=AUTH).status_code == 204
    assert not job_dir.exists()


def output_job_name(created):
    return created.json()["external_job_id"].split(".")[0]


def test_failing_step_reports_its_exit_code_and_log(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    command = ["sh", "-c", "echo something went wrong >&2; exit 3"]
    job_id = submit(client, make_spec(staging_id, command=command, backend_id="lsf")).json()["job_id"]
    status = wait(client, job_id)
    assert status["state"] == "FAILED" and status["exit_code"] == 3 and status["failure_reason"] == "nonzero_exit"
    assert "something went wrong" in read_logs(client, job_id)
    assert client.get(f"/v1/jobs/{job_id}/manifest", headers=AUTH).json()["outputs"] == []


def test_cancel_through_the_api(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    job_id = submit(client, make_spec(staging_id, command=["sleep", "300"], backend_id="lsf")).json()["job_id"]
    assert wait(client, job_id, states=("RUNNING",))["state"] == "RUNNING"
    assert client.delete(f"/v1/jobs/{job_id}", headers=AUTH).json()["state"] == "CANCELED"
    assert wait(client, job_id)["state"] == "CANCELED"


def test_job_waiting_in_the_queue_does_not_fail(lsf_gateway):
    client, _ = lsf_gateway(pend_s=2)
    staging_id = stage(client)
    job_id = submit(client, make_spec(staging_id, command=CHECKSUM, backend_id="lsf")).json()["job_id"]
    states = set()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        refresh(client)
        state = client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()["state"]
        states.add(state)
        if state in ("SUCCEEDED", "FAILED", "CANCELED"):
            break
        time.sleep(0.1)
    assert "QUEUED" in states and state == "SUCCEEDED"


def test_missing_output_fails_the_job(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    command = ["sh", "-c", "rmdir /home/checksum/result"]
    job_id = submit(client, make_spec(staging_id, command=command, backend_id="lsf")).json()["job_id"]
    status = wait(client, job_id)
    assert status["state"] == "FAILED" and status["failure_reason"] == "output_missing"


def test_unsafe_output_fails_the_job(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    command = ["sh", "-c", "ln -s /etc/passwd /home/checksum/result/leak"]
    job_id = submit(client, make_spec(staging_id, command=command, backend_id="lsf")).json()["job_id"]
    status = wait(client, job_id)
    assert status["state"] == "FAILED" and status["failure_reason"] == "staging_failed"
    assert "symlink" in status["provider_detail"] or "not a regular file" in status["provider_detail"]


def test_step_without_channels(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    spec = make_spec(staging_id, inputs=[], outputs=[], command=["echo", "hello from lsf"], backend_id="lsf")
    job_id = submit(client, spec).json()["job_id"]
    assert wait(client, job_id)["state"] == "SUCCEEDED"
    assert "hello from lsf" in read_logs(client, job_id)


def test_lsf_walltime_ends_the_job(lsf_gateway):
    client, _ = lsf_gateway(runlimit_s=0.5)
    staging_id = stage(client)
    job_id = submit(client, make_spec(staging_id, command=["sleep", "300"], backend_id="lsf")).json()["job_id"]
    status = wait(client, job_id)
    assert status["state"] == "FAILED" and status["failure_reason"] == "walltime_exceeded"


def test_gpu_step_on_a_gpu_profile_runs_with_its_gpu(lsf_gateway):
    gpu_profile = {"name": "gpu-default", "max": {"cpus": 2, "memory_mib": 8192, "walltime_s": 3600, "gpus": 1}}
    client, _ = lsf_gateway(profiles=[gpu_profile])
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    spec = make_spec(
        staging_id,
        inputs=[],
        outputs=[],
        profile="gpu-default",
        resources={"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 1},
        command=["sh", "-c", 'echo "gpu=$CUDA_VISIBLE_DEVICES"'],
        backend_id="lsf",
    )
    job_id = submit(client, spec).json()["job_id"]
    assert wait(client, job_id)["state"] == "SUCCEEDED"
    assert "gpu=0" in read_logs(client, job_id)


def test_gpu_step_beyond_the_profile_is_refused_before_submission(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    resources = {"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 1}
    response = submit(client, make_spec(staging_id, resources=resources, backend_id="lsf"))
    assert response.status_code == 422


def test_relative_command_runs_in_the_images_workdir(lsf_gateway):
    client, _ = lsf_gateway()
    staging_id = stage(client)
    runtime = {"type": "container", "image": make_spec("x")["runtime"]["image"], "workdir": "/home/checksum/data"}
    spec = make_spec(staging_id, command=["ls", "sub"], runtime=runtime, backend_id="lsf")
    job_id = submit(client, spec).json()["job_id"]
    assert wait(client, job_id)["state"] == "SUCCEEDED"
    assert "b.txt" in read_logs(client, job_id)
