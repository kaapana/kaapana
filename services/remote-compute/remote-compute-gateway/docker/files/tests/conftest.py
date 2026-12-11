import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import GatewayConfig, LsfConfig, SshConfig  # noqa: E402
from app.main import create_app  # noqa: E402
from fake_provider import FakeProvider  # noqa: E402

TOKEN = "test-token"
IMAGE = "registry.example/kaapana/remote-checksum@sha256:" + "c" * 64
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_config(tmp_path: Path, **overrides) -> GatewayConfig:
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    config = {
        "backend_id": "fake",
        "token_file": token_file,
        "data_dir": tmp_path / "data",
        "allowed_image_prefixes": ["registry.example/kaapana/"],
        "profiles": [{"name": "cpu-default", "max": {"cpus": 4, "memory_mib": 8192, "walltime_s": 3600, "gpus": 0}}],
        "limits": {"max_input_bytes": 1024 * 1024, "max_log_bytes": 64 * 1024},
        "status_interval_s": 0,
        "provider": {"type": "docker"},
    }
    config.update(overrides)
    return GatewayConfig(**config)


def make_spec(staging_id: str, **overrides) -> dict:
    spec = {
        "kaapana": {"workflow_run_id": "run-1", "dag_id": "remote-hello-demo", "task_id": "checksum"},
        "backend_id": "fake",
        "profile": "cpu-default",
        "resources": {"cpus": 1, "memory_mib": 512, "walltime_s": 600, "gpus": 0},
        "runtime": {"type": "container", "image": IMAGE},
        "command": ["python3", "-u", "checksum.py"],
        "env": [{"name": "HASH_ALGO", "value": "sha256"}],
        "staging_id": staging_id,
        "inputs": [{"channel": "data", "mounted_path": "/home/checksum/data"}],
        "outputs": [{"channel": "result", "mounted_path": "/home/checksum/result"}],
    }
    spec.update(overrides)
    return spec


def tar_bytes(files: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def config(tmp_path):
    return make_config(tmp_path)


@pytest.fixture
def client(config, provider):
    from fastapi.testclient import TestClient

    return TestClient(create_app(config=config, provider=provider))


def refresh(client) -> None:
    """
    Check the jobs with the scheduler and fetch the outputs of succeeded ones, as the gateway's periodic loops do;
    requests only read the stored state.
    """
    gateway = client.app.state.gateway
    gateway.refresh_if_due()
    gateway.finalize_pending()


def stage(client, files=None) -> str:
    staging_id = client.post("/v1/staging", headers=AUTH).json()["staging_id"]
    body = tar_bytes(files or {"a.txt": b"alpha", "sub/b.txt": b"beta"})
    response = client.put(
        f"/v1/staging/{staging_id}/inputs/data",
        content=body,
        headers={**AUTH, "Content-Type": "application/x-tar", "X-Content-SHA256": sha256(body)},
    )
    assert response.status_code == 200, response.text
    return staging_id


FAKE_LSF = Path(__file__).resolve().parent / "fake_lsf.py"
SSH_CONFIG = SshConfig(host="worker.example", user="kaapana", key_file="/k/id", known_hosts_file="/k/known")


def make_fake_lsf(root: Path, **settings) -> LsfConfig:
    """
    Put fake LSF and Apptainer commands below root and return an LsfConfig whose profile script finds them,
    the way profile.lsf puts the real ones on the PATH. Keyword arguments become FAKE_LSF_* variables.
    """
    bin_dir, state = root / "bin", root / "lsf-state"
    bin_dir.mkdir(parents=True)
    state.mkdir()
    for name in ("bsub", "bjobs", "bkill", "bqueues", "apptainer"):
        wrapper = bin_dir / name
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_LSF))} {name} "$@"\n')
        wrapper.chmod(0o755)
    exports = {"PATH": f"{bin_dir}:$PATH", "FAKE_LSF_DIR": str(state)}
    exports.update({f"FAKE_LSF_{key.upper()}": str(value) for key, value in settings.items()})
    profile = root / "profile.lsf"
    profile.write_text("".join(f'export {name}="{value}"\n' for name, value in exports.items()))
    return LsfConfig(
        queues={"cpu-default": "short", "gpu-default": "gpu"},
        job_root=str(root / "jobs"),
        profile_script=str(profile),
        apptainer_cache_dir=str(root / "apptainer-cache"),
    )


def lsf_calls(config: LsfConfig) -> list:
    calls = Path(config.profile_script).parent / "lsf-state" / "calls.log"
    return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []


class LoopbackSsh:
    """
    Runner that checks an ssh command line and runs its remote command with a local shell, as sshd would.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        assert args[0] == "ssh" and "BatchMode=yes" in args and "StrictHostKeyChecking=yes" in args
        assert args[-2] == "kaapana@worker.example"
        self.calls.append(args)
        return subprocess.run(["sh", "-c", args[-1]], env=os.environ.copy(), **kwargs)
