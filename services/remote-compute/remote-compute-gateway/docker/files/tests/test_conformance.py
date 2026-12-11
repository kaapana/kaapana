import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List

import pytest
from app.providers.base import SchedulerProvider
from app.providers.docker import DockerProvider
from app.providers.lsf import LsfProvider
from app.providers.ssh import SshTransport
from conftest import SSH_CONFIG, LoopbackSsh, make_fake_lsf, make_spec, tar_bytes
from fake_provider import FakeProvider
from remote_compute_contract import FailureReason, JobSpec, JobState
from remote_compute_contract.archive import safe_extract

DOCKER_IMAGE = os.getenv("REMOTE_COMPUTE_DOCKER_TEST_IMAGE", "")


@dataclass
class ProviderCase:
    name: str
    provider: Callable[[str, Path], SchedulerProvider]
    command: Callable[[str], List[str]]
    image: str
    timeout_s: float


def fake_case() -> ProviderCase:
    def provider(scenario, root):
        if scenario == "fail":
            return FakeProvider(states=("QUEUED", "FAILED"))
        if scenario == "long":
            return FakeProvider(states=("QUEUED", "RUNNING"))
        return FakeProvider()

    return ProviderCase("fake", provider, lambda scenario: ["true"], make_spec("x")["runtime"]["image"], 1)


CONFORMANCE_COMMANDS = {
    "success": ["sh", "-c", "ls /home/checksum/data > /home/checksum/result/checksums.txt; echo hashed"],
    "fail": ["sh", "-c", "exit 3"],
    "long": ["sleep", "300"],
}


def docker_case() -> ProviderCase:
    return ProviderCase(
        "docker", lambda scenario, root: DockerProvider(), CONFORMANCE_COMMANDS.__getitem__, DOCKER_IMAGE, 60
    )


def lsf_case(over_ssh: bool) -> ProviderCase:
    def provider(scenario, root):
        config = make_fake_lsf(root / "cluster")
        if over_ssh:
            return LsfProvider(config, runner=LoopbackSsh(), ssh=SshTransport(SSH_CONFIG))
        return LsfProvider(config)

    name = "lsf-ssh" if over_ssh else "lsf"
    return ProviderCase(name, provider, CONFORMANCE_COMMANDS.__getitem__, make_spec("x")["runtime"]["image"], 30)


CASES = [fake_case(), lsf_case(over_ssh=False), lsf_case(over_ssh=True)]
if DOCKER_IMAGE:
    CASES.append(docker_case())


@pytest.fixture(params=CASES, ids=lambda case: case.name)
def case(request):
    return request.param


def prepare(tmp_path: Path, case: ProviderCase, scenario: str):
    workdir = tmp_path / "stg_1"
    safe_extract_target = workdir / "inputs" / "data"
    archive = tmp_path / "input.tar"
    archive.write_bytes(tar_bytes({"a.txt": b"alpha"}))
    safe_extract(archive, safe_extract_target)
    (workdir / "outputs" / "result").mkdir(parents=True)
    spec = JobSpec(
        **make_spec("stg_1", command=case.command(scenario), runtime={"type": "container", "image": case.image})
    )
    return case.provider(scenario, tmp_path), spec, workdir


def wait_for(provider, external_id, states, timeout_s):
    deadline = time.monotonic() + timeout_s
    while True:
        status = provider.status(external_id)
        if status.state in states or time.monotonic() > deadline:
            return status
        time.sleep(0.2)


def test_success_writes_outputs(tmp_path, case):
    provider, spec, workdir = prepare(tmp_path, case, "success")
    provider.validate(spec)
    external_id = provider.submit(spec, workdir, "kc-c0f0a0ce0001")
    assert external_id
    status = wait_for(provider, external_id, {JobState.SUCCEEDED, JobState.FAILED}, case.timeout_s)
    assert status.state == JobState.SUCCEEDED and status.exit_code == 0
    provider.fetch_outputs(external_id, workdir, ["result"])
    assert (workdir / "outputs" / "result" / "checksums.txt").is_file()
    provider.cleanup(external_id)


def test_failure_reports_exit_code(tmp_path, case):
    provider, spec, workdir = prepare(tmp_path, case, "fail")
    external_id = provider.submit(spec, workdir, "kc-c0f0a0ce0002")
    status = wait_for(provider, external_id, {JobState.SUCCEEDED, JobState.FAILED}, case.timeout_s)
    assert status.state == JobState.FAILED
    assert status.failure_reason == FailureReason.NONZERO_EXIT and status.exit_code not in (None, 0)
    provider.cleanup(external_id)


def test_logs_page_until_eof(tmp_path, case):
    provider, spec, workdir = prepare(tmp_path, case, "success")
    external_id = provider.submit(spec, workdir, "kc-c0f0a0ce0003")
    wait_for(provider, external_id, {JobState.SUCCEEDED, JobState.FAILED}, case.timeout_s)
    text, cursor = "", None
    for _ in range(100):
        chunk = provider.logs(external_id, cursor, 4, finished=True)
        assert len(chunk.data) <= 4
        text += chunk.data
        cursor = chunk.next_cursor
        if chunk.eof:
            break
    assert "hashed" in text
    provider.cleanup(external_id)


def test_cancel_is_idempotent(tmp_path, case):
    provider, spec, workdir = prepare(tmp_path, case, "long")
    external_id = provider.submit(spec, workdir, "kc-c0f0a0ce0004")
    wait_for(provider, external_id, {JobState.RUNNING}, case.timeout_s)
    provider.cancel(external_id)
    provider.cancel(external_id)
    status = wait_for(provider, external_id, {JobState.CANCELED, JobState.FAILED}, case.timeout_s)
    assert status.state.is_terminal
    provider.cleanup(external_id)


def test_unknown_jobs(tmp_path, case):
    provider = case.provider("success", tmp_path)
    assert provider.status("kc-does-not-exist").state == JobState.UNKNOWN
    provider.cancel("kc-does-not-exist")
    provider.cleanup("kc-does-not-exist")
