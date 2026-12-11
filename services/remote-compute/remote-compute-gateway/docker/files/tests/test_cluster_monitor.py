import json
import logging
import subprocess
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest
from app.config import LsfConfig, MonitorConfig, ProviderConfig
from app.providers import build_provider
from app.providers.lsf import LsfProvider
from app.providers.monitor import ClusterMonitor
from conftest import make_fake_lsf, make_spec
from pydantic import ValidationError
from remote_compute_contract import JobSpec, JobState

TOKEN = "monitor-key-never-logged"
NOW = datetime.fromisoformat("2026-12-07T12:00:00+00:00").timestamp()
FRESH = "2026-12-07T11:59:00Z"


class FakeMonitor:
    def __init__(self, cpu=None, gpu=None, as_of=FRESH, notice=None, error=None):
        self.answers = {"cpu": cpu or [], "gpu": gpu or []}
        self.as_of, self.notice, self.error = as_of, notice, error
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers), timeout))
        if self.error:
            raise self.error
        kind = "gpu" if "/gpu/jobs" in url else "cpu"
        return json.dumps(
            {"revision": "2026-10-29", "asOf": self.as_of, "data": self.answers[kind], "notice": self.notice}
        ).encode()


class Recorder:
    def __init__(self, stdout=b""):
        self.stdout, self.calls = stdout, []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, self.stdout, b"")

    def script(self):
        return self.calls[-1][-1]


def monitor_config(tmp_path, **overrides):
    token_file = tmp_path / "monitor-key"
    token_file.write_text(TOKEN + "\n")
    settings = {
        "url": "https://monitor.example/api/v1",
        "token_file": token_file,
        "queues": {"cpu": ["short", "medium", "long", "verylong", "highmem"], "gpu": ["gpu", "gpu-pro"]},
    }
    settings.update(overrides)
    return MonitorConfig(**settings)


def provider_with(tmp_path, fake, queues=None, stdout=b""):
    config = LsfConfig(queues=queues or {"cpu-default": "short", "gpu-default": "gpu"}, job_root="/cluster/jobs")
    monitor = ClusterMonitor(monitor_config(tmp_path), config.queues.values(), fetch=fake, clock=lambda: NOW)
    runner = Recorder(stdout=stdout)
    return LsfProvider(config, runner=runner, monitor=monitor), runner


PENDING_GPU = {
    "id": 7,
    "name": "kc-000000000001",
    "queue": "gpu",
    "status": "pending",
    "pendReason": {"key": "gpu_resources", "text": "Not enough GPUs on any host;"},
    "startEstimate": {"p50Time": "2026-12-07T13:40:00Z"},
}
RUNNING_CPU = {"id": 8, "name": "kc-000000000002", "queue": "short", "status": "running", "hosts": ["node12"]}
RUNNING_GPU = {"id": 9, "name": "kc-000000000003", "queue": "gpu", "status": "running", "gpus": [{"host": "gpu18"}]}
FINISHED_CPU = {"id": 10, "name": "kc-000000000004", "queue": "short", "status": "finished", "endState": "done"}


def test_waiting_and_running_jobs_need_no_command_on_the_cluster(tmp_path):
    provider, runner = provider_with(tmp_path, FakeMonitor(cpu=[RUNNING_CPU], gpu=[PENDING_GPU, RUNNING_GPU]))
    ids = ["kc-000000000001.7", "kc-000000000002.8", "kc-000000000003.9"]
    statuses = provider.statuses(ids)
    assert runner.calls == []
    pending = statuses["kc-000000000001.7"]
    assert pending.state == JobState.QUEUED and pending.provider_state == "PEND"
    assert pending.detail == "queue gpu: Not enough GPUs on any host, expected to start around 13:40 UTC"
    assert statuses["kc-000000000002.8"].state == JobState.RUNNING
    assert statuses["kc-000000000002.8"].detail == "on node12"
    assert statuses["kc-000000000003.9"].detail == "on gpu18"


def test_finished_and_unlisted_jobs_are_asked_from_lsf(tmp_path):
    stdout = (
        b"exit kc-000000000004=0\nexit kc-000000000005=\nbjobs=10|DONE|-|-|-|-|short\nbjobs=11|RUN|-|-|-|node3|short\n"
    )
    provider, runner = provider_with(tmp_path, FakeMonitor(cpu=[RUNNING_CPU, FINISHED_CPU]), stdout=stdout)
    statuses = provider.statuses(["kc-000000000002.8", "kc-000000000004.10", "kc-000000000005.11"])
    assert len(runner.calls) == 1
    script = runner.script()
    assert "bjobs" in script and script.endswith("10 11 2>&1 | sed 's/^/bjobs=/'")
    assert "kc-000000000002" not in script
    assert statuses["kc-000000000002.8"].state == JobState.RUNNING
    assert statuses["kc-000000000004.10"].state == JobState.SUCCEEDED
    assert statuses["kc-000000000005.11"].state == JobState.RUNNING


@pytest.mark.parametrize(
    "fake",
    [
        FakeMonitor(cpu=[RUNNING_CPU], error=urllib.error.HTTPError("u", 503, "unavailable", None, None)),
        FakeMonitor(cpu=[RUNNING_CPU], error=urllib.error.URLError("timed out")),
        FakeMonitor(cpu=[RUNNING_CPU], error=TimeoutError()),
        FakeMonitor(cpu=[RUNNING_CPU], as_of="2026-12-07T11:00:00Z"),
        FakeMonitor(cpu=[RUNNING_CPU], as_of=None),
        FakeMonitor(cpu=[RUNNING_CPU], as_of="2026-12-07T11:59:00"),
    ],
    ids=["http-error", "unreachable", "timeout", "old-data", "undated", "no-timezone"],
)
def test_unusable_monitor_falls_back_to_lsf(tmp_path, caplog, fake):
    provider, runner = provider_with(tmp_path, fake, stdout=b"exit kc-000000000002=\nbjobs=8|RUN|-|-|-|node12|short\n")
    with caplog.at_level(logging.WARNING):
        status = provider.status("kc-000000000002.8")
    assert len(runner.calls) == 1 and status.state == JobState.RUNNING
    assert "asking LSF instead" in caplog.text and TOKEN not in caplog.text


def test_broken_answers_fall_back_to_lsf(tmp_path, caplog):
    for body in (b"not json", b'{"data": {"id": 8}}', b"[]"):
        provider, runner = provider_with(tmp_path, lambda url, headers, timeout, body=body: body)
        with caplog.at_level(logging.WARNING):
            provider.status("kc-000000000002.8")
        assert len(runner.calls) == 1
    assert TOKEN not in caplog.text


def test_unexpected_monitor_failure_falls_back_to_lsf(tmp_path, caplog):
    provider, runner = provider_with(tmp_path, FakeMonitor())
    provider.monitor.statuses = lambda lsf_ids: 1 / 0
    with caplog.at_level(logging.WARNING):
        provider.status("kc-000000000002.8")
    assert len(runner.calls) == 1 and "cluster monitor failed" in caplog.text


def test_request_carries_key_revision_and_job_name_filter(tmp_path):
    fake = FakeMonitor()
    provider, _ = provider_with(tmp_path, fake, queues={"cpu-default": "short"})
    provider.status("kc-000000000002.8")
    [(url, headers, timeout)] = fake.calls
    assert url.startswith("https://monitor.example/api/v1/cpu/jobs?")
    assert "name=kc-" in url and "status=running%2Cpending%2Csuspended%2Cfinished" in url
    assert headers["Authorization"] == f"Bearer {TOKEN}" and headers["X-Api-Revision"] == "2026-10-29"
    assert TOKEN not in url and timeout == 10


def test_untracked_queues_skip_the_monitor(tmp_path):
    fake = FakeMonitor()
    provider, runner = provider_with(tmp_path, fake, queues={"cpu-default": "gpu-interactive"})
    provider.status("kc-000000000002.8")
    assert fake.calls == [] and len(runner.calls) == 1


def test_queue_lists_are_configurable_and_untracked_profiles_are_logged(tmp_path, caplog):
    config = monitor_config(tmp_path, queues={"gpu": ["a100"], "cpu": ["batch"]})
    assert ClusterMonitor(config, ["batch", "a100"], fetch=FakeMonitor()).kinds == ["cpu", "gpu"]
    with caplog.at_level(logging.WARNING):
        assert ClusterMonitor(config, ["short"], fetch=FakeMonitor()).kinds == []
    assert "tracks none of the profiles' queues" in caplog.text
    with pytest.raises(ValidationError):
        monitor_config(tmp_path, queues={"interactive": ["short"]})


def test_no_jobs_no_request(tmp_path):
    fake = FakeMonitor()
    provider, runner = provider_with(tmp_path, fake)
    assert provider.statuses([]) == {}
    assert fake.calls == [] and runner.calls == []


def test_notice_is_logged_once(tmp_path, caplog):
    provider, _ = provider_with(tmp_path, FakeMonitor(cpu=[RUNNING_CPU], notice="revision 2027-01-01 is out"))
    with caplog.at_level(logging.WARNING):
        provider.status("kc-000000000002.8")
        provider.status("kc-000000000002.8")
    assert caplog.text.count("revision 2027-01-01 is out") == 1


def test_finished_job_reports_the_containers_exit_code_not_the_monitors(tmp_path):
    provider = LsfProvider(make_fake_lsf(tmp_path / "cluster"))
    job = JobSpec(**make_spec("stg_1", inputs=[], outputs=[], command=["sh", "-c", "exit 3"]))
    external_id = provider.submit(job, None, "kc-0123456789ab")
    lsf_id = external_id.split(".")[1]
    finished = {"id": lsf_id, "queue": "short", "status": "finished", "endState": "failed", "exitCode": 99}
    fake = FakeMonitor(cpu=[finished], as_of=datetime.now(timezone.utc).isoformat())
    provider.monitor = ClusterMonitor(monitor_config(tmp_path), ["short"], fetch=fake, clock=time.time)
    deadline = time.monotonic() + 20
    status = provider.status(external_id)
    while status.state not in (JobState.SUCCEEDED, JobState.FAILED) and time.monotonic() < deadline:
        time.sleep(0.1)
        status = provider.status(external_id)
    assert status.state == JobState.FAILED and status.exit_code == 3
    assert fake.calls


@pytest.mark.parametrize(
    "overrides",
    [{"url": "http://monitor.example/api/v1"}, {"url": "https://monitor.example/api?key=x"}, {"max_age_s": 1}],
)
def test_bad_monitor_settings_are_rejected(tmp_path, overrides):
    with pytest.raises(ValidationError):
        monitor_config(tmp_path, **overrides)


def test_build_provider_with_monitor(tmp_path):
    config = monitor_config(tmp_path)
    lsf = {"queues": {"cpu-default": "short"}, "job_root": "/cluster/jobs", "monitor": config.model_dump()}
    provider = build_provider(ProviderConfig(type="lsf", lsf=lsf))
    assert isinstance(provider.monitor, ClusterMonitor) and provider.monitor.kinds == ["cpu"]
    assert build_provider(ProviderConfig(type="lsf", lsf={**lsf, "monitor": None})).monitor is None


def test_missing_key_file_stops_the_start(tmp_path):
    config = monitor_config(tmp_path)
    lsf = {"queues": {"cpu-default": "short"}, "job_root": "/cluster/jobs"}
    lsf["monitor"] = {**config.model_dump(), "token_file": Path(tmp_path / "missing")}
    with pytest.raises(FileNotFoundError):
        build_provider(ProviderConfig(type="lsf", lsf=lsf))
