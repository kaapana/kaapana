import importlib
import io
import json
import pickle
import ssl
import tarfile

import pytest
from kaapana_containers.kubernetes.utils import ImageResolutionError, ResolvedImage
from pydantic import ValidationError
from remote_compute_contract import IDEMPOTENCY_KEY_HEADER, CapabilityMismatch, JobState, KaapanaContext, Profile
from task_api.processing_container import pc_models, task_models
from task_api.runners.ChannelStore import LocalChannelStore
from task_api.runners.RemoteRunner import (
    MANIFEST_FILENAME,
    RemoteBackend,
    RemoteComputeError,
    RemoteJobFailed,
    RemoteRunner,
    RemoteTaskRun,
)

from .fake_gateway import TOKEN, FakeGateway

IMAGE = "registry.example/remote-checksum@sha256:" + "b" * 64
RUN_CONTEXT = {
    "KAAPANA_WORKFLOW_RUN_ID": "run-1",
    "KAAPANA_DAG_ID": "remote-hello-demo",
    "KAAPANA_TASK_ID": "checksum",
    "KAAPANA_IMAGE": IMAGE,
}
CONTEXT = KaapanaContext(workflow_run_id="run-1", dag_id="remote-hello-demo", task_id="checksum")
CHANNELS = LocalChannelStore()


@pytest.fixture
def dirs(tmp_path):
    data = tmp_path / "workflow" / "upstream" / "data"
    (data / "sub").mkdir(parents=True)
    (data / "a.txt").write_text("alpha")
    (data / "sub" / "b.txt").write_text("beta")
    result = tmp_path / "workflow" / "checksum" / "result"
    result.mkdir(parents=True)
    return data, result


def make_template(env=None) -> pc_models.TaskTemplate:
    return pc_models.TaskTemplate(
        identifier="checksum",
        description="Hash every input file",
        command=["python3", "-u", "checksum.py"],
        inputs=[pc_models.IOMount(name="data", mounted_path="/home/checksum/data")],
        outputs=[pc_models.IOMount(name="result", mounted_path="/home/checksum/result")],
        env=env if env is not None else [pc_models.TaskTemplateEnv(name="HASH_ALGO", value="sha256")],
    )


def make_task(dirs, template=None, image=IMAGE, config=None, extra_env=None, name="demo-run-1-checksum"):
    data, result = dirs
    env = [pc_models.BaseEnv(name=k, value=v) for k, v in RUN_CONTEXT.items()]
    env += [pc_models.BaseEnv(name=k, value=v) for k, v in (extra_env or {}).items()]
    return task_models.Task(
        name=name,
        image=image,
        taskTemplate=template or make_template(),
        inputs=[task_models.IOVolume(name="data", volume_source=task_models.HostPathVolume(host_path=str(data)))],
        outputs=[task_models.IOVolume(name="result", volume_source=task_models.HostPathVolume(host_path=str(result)))],
        env=env,
        config=config
        or task_models.RemoteExecutionConfig(backend_id="fake", resources=task_models.RemoteResources(cpus=2)),
    )


def submit(runner, task, idempotency_key="demo-run-1-checksum", **kwargs):
    return runner.run(task, CONTEXT, CHANNELS, idempotency_key, **kwargs)


def wait_until_terminal(runner, task_run, limit=10):
    for _ in range(limit):
        status = runner.status(task_run)
        if status.state.is_terminal:
            return status
    raise AssertionError("job never finished")


def test_run_status_fetch_outputs(runner, gateway, dirs):
    data, result = dirs
    task_run = submit(runner, make_task(dirs))

    assert isinstance(task_run, RemoteTaskRun)
    assert task_run.mode == "remote"
    assert task_run.external_job_id == f"fake-{task_run.id}"

    spec = gateway.submitted[0]
    assert spec.command == ["python3", "-u", "checksum.py"]
    assert [(b.channel, b.mounted_path) for b in spec.inputs] == [("data", "/home/checksum/data")]
    assert [(b.channel, b.mounted_path) for b in spec.outputs] == [("result", "/home/checksum/result")]
    assert spec.resources.cpus == 2
    assert spec.kaapana.workflow_run_id == "run-1"
    assert spec.kaapana.dag_id == "remote-hello-demo"

    assert wait_until_terminal(runner, task_run).state == JobState.SUCCEEDED
    manifest = runner.fetch_outputs(task_run, CHANNELS)

    checksums = (result / "checksums.txt").read_text()
    assert "data/a.txt" in checksums and "data/sub/b.txt" in checksums
    written = json.loads((result.parent / MANIFEST_FILENAME).read_text())
    assert written["job_id"] == task_run.id == manifest.job_id
    assert written["image"] == IMAGE


def test_task_run_survives_pickling(runner, dirs):
    task_run = submit(runner, make_task(dirs))
    restored = pickle.loads(pickle.dumps(task_run))
    assert restored.id == task_run.id
    assert isinstance(restored.config, task_models.RemoteExecutionConfig)


def test_cleanup_deletes_staging(runner, gateway, dirs):
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    runner.cleanup(task_run)
    runner.cleanup(task_run)
    assert gateway.deleted_stagings == [task_run.staging_id]


def test_only_declared_env_and_run_context_are_sent(runner, gateway, dirs):
    task = make_task(
        dirs,
        extra_env={"HASH_ALGO": "md5", "UNDECLARED": "x", "KAAPANA_CLIENT_SECRET": "s3cr3t", "KAAPANA_MINIO_URL": "u"},
    )
    submit(runner, task)
    sent = {e.name: e.value for e in gateway.submitted[0].env}
    assert sent == {"HASH_ALGO": "md5", **RUN_CONTEXT}


def test_template_declaring_a_secret_is_rejected_before_any_request(runner, gateway, dirs):
    template = make_template(env=[pc_models.TaskTemplateEnv(name="API_TOKEN", value="")])
    with pytest.raises(ValidationError, match="looks like a secret"):
        submit(runner, make_task(dirs, template=template))
    assert gateway.requests == []


def test_unpinned_image_is_rejected_before_any_request(runner, gateway, dirs):
    with pytest.raises(ValidationError, match="pinned by digest"):
        submit(runner, make_task(dirs, image="registry.example/remote-checksum:1.0"))
    assert gateway.requests == []


def test_request_carries_bearer_token(runner, gateway, dirs):
    submit(runner, make_task(dirs))
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in gateway.requests)


def test_capability_mismatch_fails_before_staging(runner, gateway, dirs):
    config = task_models.RemoteExecutionConfig(backend_id="fake", resources=task_models.RemoteResources(cpus=64))
    with pytest.raises(CapabilityMismatch, match="cpus=64"):
        submit(runner, make_task(dirs, config=config))
    assert gateway.stagings == {}


def test_input_size_limit_rolls_back_staging(runner, dirs, monkeypatch):
    small = FakeGateway(max_input_bytes=10)
    monkeypatch.setattr(RemoteRunner, "transport", small.transport)
    with pytest.raises(RemoteComputeError, match="exceed"):
        submit(runner, make_task(dirs))
    assert small.stagings == {} and len(small.deleted_stagings) == 1
    assert small.submitted == []


def test_backend_mismatch_is_detected(runner, dirs, monkeypatch):
    other = FakeGateway(backend_id="other")
    monkeypatch.setattr(RemoteRunner, "transport", other.transport)
    with pytest.raises(CapabilityMismatch, match="backend"):
        submit(runner, make_task(dirs))


def test_unknown_backend(runner, dirs):
    config = task_models.RemoteExecutionConfig(backend_id="missing")
    with pytest.raises(RemoteComputeError, match="no remote compute backend 'missing' configured"):
        submit(runner, make_task(dirs, config=config))


def test_requires_remote_config_and_resolved_template(runner, dirs):
    with pytest.raises(ValueError, match="RemoteExecutionConfig"):
        submit(runner, make_task(dirs, config=task_models.K8sConfig()))
    task = make_task(dirs)
    task.taskTemplate = "checksum"
    with pytest.raises(ValueError, match="resolved TaskTemplate"):
        submit(runner, task)


def test_repeated_submission_returns_the_original_job(runner, gateway, dirs):
    first = submit(runner, make_task(dirs))
    second = submit(runner, make_task(dirs))
    assert second.id == first.id
    assert second.staging_id == first.staging_id
    assert len(gateway.jobs) == 1
    assert len(gateway.deleted_stagings) == 1 and gateway.deleted_stagings[0] != first.staging_id


def test_new_idempotency_key_starts_a_new_job(runner, gateway, dirs):
    first = submit(runner, make_task(dirs), idempotency_key="demo-run-1-checksum-try1")
    retry = submit(runner, make_task(dirs), idempotency_key="demo-run-1-checksum-try2")
    assert retry.id != first.id and retry.staging_id != first.staging_id
    assert len(gateway.jobs) == 2 and gateway.deleted_stagings == []


def test_same_key_with_different_request_conflicts(runner, gateway, dirs):
    first = submit(runner, make_task(dirs))
    with pytest.raises(RemoteComputeError) as error:
        submit(runner, make_task(dirs, extra_env={"HASH_ALGO": "md5"}))
    assert error.value.code == "idempotency_conflict" and error.value.status_code == 409
    assert list(gateway.stagings) == [first.staging_id] and len(gateway.deleted_stagings) == 1


def test_submission_is_retried_with_the_same_key_after_a_lost_answer(runner, gateway, dirs, monkeypatch):
    import httpx

    lost = {"left": 1}

    def answer_lost(request):
        response = gateway.handle(request)
        if request.url.path == "/v1/jobs" and lost["left"]:
            lost["left"] -= 1
            raise httpx.ReadTimeout("timed out", request=request)
        return response

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(answer_lost))
    task_run = submit(runner, make_task(dirs))
    assert len(gateway.jobs) == 1 and gateway.deleted_stagings == []
    assert task_run.staging_id in gateway.stagings


def test_unavailable_gateway_keeps_the_staging_area_of_a_job_it_may_have_accepted(runner, gateway, dirs, monkeypatch):
    import httpx

    keys = []

    def unavailable(request):
        if request.url.path == "/v1/jobs":
            keys.append(request.headers[IDEMPOTENCY_KEY_HEADER])
            return httpx.Response(503)
        return gateway.handle(request)

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(unavailable))
    with pytest.raises(RemoteComputeError) as error:
        submit(runner, make_task(dirs))
    assert error.value.status_code == 503
    assert keys == ["demo-run-1-checksum"] * RemoteRunner.submit_attempts
    assert len(gateway.stagings) == 1 and gateway.deleted_stagings == []


def test_stop_cancels_and_is_idempotent(runner, gateway, dirs):
    task_run = submit(runner, make_task(dirs))
    runner.stop(task_run)
    runner.stop(task_run)
    assert gateway.canceled == [task_run.id]
    assert gateway.deleted_stagings == [task_run.staging_id]
    assert runner.status(task_run).state == JobState.CANCELED
    with pytest.raises(RemoteJobFailed, match="CANCELED"):
        runner.fetch_outputs(task_run, CHANNELS)


def test_stop_ignores_unknown_job_and_keeps_the_staging_area_of_a_running_one(runner, gateway, dirs, caplog):
    task_run = submit(runner, make_task(dirs))
    task_run.id = "job_missing"
    with caplog.at_level("INFO"):
        runner.stop(task_run)
    assert gateway.deleted_stagings == [] and "Keeping the staging area" in caplog.text


def test_failed_job_raises_with_manifest(runner, dirs, monkeypatch):
    failing = FakeGateway(program=lambda inputs, outputs, env: (3, "boom\n"))
    monkeypatch.setattr(RemoteRunner, "transport", failing.transport)
    task_run = submit(runner, make_task(dirs))
    assert wait_until_terminal(runner, task_run).state == JobState.FAILED
    with pytest.raises(RemoteJobFailed, match="nonzero_exit") as error:
        runner.fetch_outputs(task_run, CHANNELS)
    assert error.value.manifest.exit_code == 3


def test_output_checksum_mismatch_leaves_channel_untouched(runner, gateway, dirs):
    _, result = dirs
    gateway.tamper_output = lambda body: body[:-1] + b"\x01"
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    with pytest.raises(RemoteJobFailed, match="checksum"):
        runner.fetch_outputs(task_run, CHANNELS)
    assert list(result.iterdir()) == []


def test_file_list_mismatch_is_rejected(runner, gateway, dirs):
    def drop_files(manifest):
        manifest["outputs"][0]["files"][0]["sha256"] = "0" * 64
        return manifest

    gateway.tamper_manifest = drop_files
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    with pytest.raises(RemoteJobFailed, match="checksum"):
        runner.fetch_outputs(task_run, CHANNELS)


def test_unsafe_output_archive_is_rejected(runner, gateway, dirs, tmp_path):
    _, result = dirs
    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w") as tar:
        member = tarfile.TarInfo("../escaped.txt")
        member.size = 4
        tar.addfile(member, io.BytesIO(b"evil"))
    evil_bytes = evil.getvalue()

    def serve_evil(manifest):
        import hashlib

        manifest["outputs"][0].update(sha256=hashlib.sha256(evil_bytes).hexdigest(), files=[], file_count=1)
        return manifest

    gateway.tamper_manifest = serve_evil
    gateway.tamper_output = lambda body: evil_bytes
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    with pytest.raises(RemoteJobFailed, match="escapes"):
        runner.fetch_outputs(task_run, CHANNELS)
    assert not (result.parent / "escaped.txt").exists()
    assert list(result.iterdir()) == []


def test_output_larger_than_the_limit_is_not_downloaded(runner, gateway, dirs, monkeypatch):
    _, result = dirs
    monkeypatch.setattr(RemoteRunner, "max_output_bytes", 1000)
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    with pytest.raises(RemoteJobFailed, match="limit is 1000"):
        runner.fetch_outputs(task_run, CHANNELS)
    assert not any("/outputs/" in request.url.path for request in gateway.requests)
    assert list(result.iterdir()) == []


def test_download_stops_at_the_limit_whatever_the_manifest_says(runner, gateway, dirs, monkeypatch):
    _, result = dirs

    def understate(manifest):
        manifest["outputs"][0]["size_bytes"] = 10
        return manifest

    gateway.tamper_manifest = understate
    monkeypatch.setattr(RemoteRunner, "max_output_bytes", 1000)
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    with pytest.raises(RemoteJobFailed, match="exceeds the limit of 1000 bytes"):
        runner.fetch_outputs(task_run, CHANNELS)
    assert list(result.iterdir()) == []


def test_output_is_extracted_within_the_limit(runner, dirs, monkeypatch):
    module = importlib.import_module("task_api.runners.RemoteRunner")
    extract, limits = module.safe_extract, []

    def recording(archive, target, max_bytes=None):
        limits.append(max_bytes)
        return extract(archive, target, max_bytes=max_bytes)

    monkeypatch.setattr(module, "safe_extract", recording)
    monkeypatch.setattr(RemoteRunner, "max_output_bytes", 50_000)
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    runner.fetch_outputs(task_run, CHANNELS)
    assert limits == [50_000]


def test_logs_follow_until_finished(runner, dirs, caplog):
    task_run = submit(runner, make_task(dirs))
    with caplog.at_level("INFO"):
        runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    assert "hashed 2 files" in caplog.messages
    assert task_run.log_cursor is not None


def test_logs_report_each_state_change_once(runner, dirs, gateway, caplog, monkeypatch):
    monkeypatch.setattr(RemoteRunner, "poll_interval_s", 0)
    gateway.states = ("QUEUED", "QUEUED", "RUNNING", "RUNNING", "SUCCEEDED")
    gateway.provider_detail = "queue short: user limit"
    task_run = submit(runner, make_task(dirs))
    with caplog.at_level("INFO"):
        runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    reports = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"Remote job {task_run.id}")]
    assert [report.split(": ", 1)[1] for report in reports] == [
        "QUEUED [queued, queue short: user limit]",
        "RUNNING [running, queue short: user limit]",
        "SUCCEEDED [succeeded, queue short: user limit]",
    ]


def test_read_logs_advances_cursor(runner, dirs):
    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)
    first = runner.read_logs(task_run)
    second = runner.read_logs(task_run)
    assert first.data == "hashed 2 files\n"
    assert second.data == "" and second.eof


def test_logs_time_out_while_queued(runner, dirs, monkeypatch):
    stuck = FakeGateway(states=("QUEUED",))
    monkeypatch.setattr(RemoteRunner, "transport", stuck.transport)
    task_run = submit(runner, make_task(dirs))
    with pytest.raises(TimeoutError, match="queued"):
        runner.logs(task_run, follow=True, startup_timeout=-1, log_timeout=60)


def test_remote_config_is_parsed_from_dicts():
    task = task_models.Task(
        name="t",
        image=IMAGE,
        taskTemplate="checksum",
        config={"type": "remote", "backend_id": "fake", "resources": {"cpus": 4}},
    )
    assert isinstance(task.config, task_models.RemoteExecutionConfig)
    assert task.config.resources.cpus == 4
    assert task.config.timeouts.queue_s == 86400


def test_remote_config_rejects_scheduler_details():
    with pytest.raises(ValidationError):
        task_models.RemoteExecutionConfig(backend_id="fake", queue="long")


def test_mistyped_remote_config_does_not_fall_back_silently():
    with pytest.raises(ValidationError, match="queue"):
        task_models.Task(
            name="t", image=IMAGE, taskTemplate="checksum", config={"type": "remote", "backend_id": "f", "queue": "x"}
        )


def test_workdir_reaches_the_gateway(runner, gateway, dirs):
    submit(runner, make_task(dirs), workdir="/kaapana/app")
    assert gateway.submitted[0].runtime.workdir == "/kaapana/app"


def test_without_workdir_the_runtime_has_none(runner, gateway, dirs):
    submit(runner, make_task(dirs))
    assert gateway.submitted[0].runtime.workdir is None


def test_run_context_comes_from_the_kaapana_context(runner, gateway, dirs):
    forged = [pc_models.BaseEnv(name="KAAPANA_DAG_ID", value="forged")]
    submit(runner, make_task(dirs).model_copy(update={"env": forged}))
    sent = {e.name: e.value for e in gateway.submitted[0].env}
    assert {name: sent[name] for name in RUN_CONTEXT} == RUN_CONTEXT


def test_namespace_pins_the_image_before_submitting(runner, gateway, dirs, monkeypatch):
    calls = []

    def resolve(image, namespace):
        calls.append((image, namespace))
        return ResolvedImage(image=IMAGE, workdir="/kaapana/app")

    monkeypatch.setattr("task_api.runners.RemoteRunner.KubernetsUtils.resolve_image", resolve)
    submit(runner, make_task(dirs, image="registry.example/remote-checksum:0.7.0"), namespace="project-ns")

    spec = gateway.submitted[0]
    assert calls == [("registry.example/remote-checksum:0.7.0", "project-ns")]
    assert spec.runtime.image == IMAGE and spec.runtime.workdir == "/kaapana/app"
    assert {e.name: e.value for e in spec.env}["KAAPANA_IMAGE"] == IMAGE


def test_failed_image_resolution_is_a_remote_compute_error(runner, dirs, monkeypatch):
    def resolve(image, namespace):
        raise ImageResolutionError("Could not pull registry.example/remote-checksum:0.7.0: ErrImagePull")

    monkeypatch.setattr("task_api.runners.RemoteRunner.KubernetsUtils.resolve_image", resolve)
    with pytest.raises(RemoteComputeError, match="ErrImagePull"):
        submit(runner, make_task(dirs, image="registry.example/remote-checksum:0.7.0"), namespace="project-ns")


def test_max_duration_counts_an_open_walltime_as_open_walltime_s():
    fixed = task_models.RemoteExecutionConfig(backend_id="fake", resources=task_models.RemoteResources(walltime_s=600))
    open_walltime = task_models.RemoteExecutionConfig(backend_id="fake")
    difference = RemoteRunner.max_duration_s(open_walltime) - RemoteRunner.max_duration_s(fixed)
    assert difference == RemoteRunner.open_walltime_s - 600
    assert RemoteRunner.max_duration_s(fixed) > fixed.timeouts.queue_s + 600 + RemoteRunner.running_grace_s


def test_following_survives_a_short_gateway_outage(runner, gateway, dirs, monkeypatch):
    import httpx

    task_run = submit(runner, make_task(dirs))
    failures = {"left": 3}

    def flaky(request):
        if failures["left"]:
            failures["left"] -= 1
            raise httpx.ConnectError("connection refused", request=request)
        return gateway.handle(request)

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(flaky))
    runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    assert runner.status(task_run).state == JobState.SUCCEEDED


def test_following_gives_up_when_the_gateway_stays_away(runner, dirs, monkeypatch):
    import httpx

    task_run = submit(runner, make_task(dirs))

    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(refuse))
    monkeypatch.setattr(RemoteRunner, "unreachable_grace_s", 0)
    with pytest.raises(TimeoutError, match="unreachable or UNKNOWN"):
        runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)


def test_unknown_job_state_is_bounded(runner, dirs, monkeypatch):
    unknown = FakeGateway(states=("QUEUED", "UNKNOWN"))
    monkeypatch.setattr(RemoteRunner, "transport", unknown.transport)
    monkeypatch.setattr(RemoteRunner, "unreachable_grace_s", 0)
    task_run = submit(runner, make_task(dirs))
    with pytest.raises(TimeoutError, match="UNKNOWN"):
        runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)


def test_gateway_is_verified_with_system_certificates_by_default():
    assert RemoteBackend(url="https://gateway.test").verify() is True


def test_gateway_is_verified_against_the_configured_ca_file(monkeypatch, tmp_path):
    loaded = []
    monkeypatch.setattr(ssl, "create_default_context", lambda cafile=None: loaded.append(cafile) or "context")
    backend = RemoteBackend(url="https://gateway.test", ca_file=tmp_path / "gateway-ca.pem")
    assert backend.verify() == "context"
    assert loaded == [str(tmp_path / "gateway-ca.pem")]


def test_missing_ca_file_is_reported(tmp_path):
    backend = RemoteBackend(url="https://gateway.test", ca_file=tmp_path / "missing.pem")
    with pytest.raises(RemoteComputeError, match="cannot load the CA file"):
        backend.verify()


@pytest.mark.parametrize("url", ["http://gateway.test", "ftp://gateway.test", "gateway.test:8443"])
def test_token_is_never_sent_unencrypted_by_default(url):
    with pytest.raises(ValidationError, match="https"):
        RemoteBackend(url=url)


def test_plain_http_needs_an_explicit_opt_in():
    assert RemoteBackend(url="http://gateway.test", allow_insecure_http=True).url == "http://gateway.test"


def test_backend_poll_interval_overrides_the_default(runner, dirs, tmp_path, monkeypatch):
    backends = tmp_path / "backends.yaml"
    backends.write_text(backends.read_text() + "    poll_interval_s: 30\n")
    stuck = FakeGateway(states=("QUEUED", "QUEUED", "RUNNING", "SUCCEEDED"))
    monkeypatch.setattr(RemoteRunner, "transport", stuck.transport)
    task_run = submit(runner, make_task(dirs))
    module = importlib.import_module("task_api.runners.RemoteRunner")
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    assert sleeps and set(sleeps) == {30}
    with pytest.raises(ValidationError):
        RemoteBackend(url="https://gateway.test", poll_interval_s=0.1)


def test_submission_may_take_as_long_as_a_transfer(runner, gateway, dirs, monkeypatch):
    import httpx

    timeouts = {}

    def recording(request):
        timeouts[(request.method, request.url.path)] = request.extensions["timeout"]["read"]
        return gateway.handle(request)

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(recording))
    config = task_models.RemoteExecutionConfig(
        backend_id="fake", timeouts=task_models.RemoteTimeouts(request_s=120, staging_s=3600)
    )
    submit(runner, make_task(dirs, config=config))
    assert timeouts[("POST", "/v1/jobs")] == 3600
    assert timeouts[("GET", "/v1/capabilities")] == 120


def test_backends_file_errors_never_show_its_values(runner, tmp_path):
    backends = tmp_path / "backends.yaml"
    backends.write_text("backends:\n  fake:\n    url: https://gateway.test\n    token: not-for-the-log\n")
    with pytest.raises(RemoteComputeError) as error:
        runner.load_backends()
    assert "token" in str(error.value) and "not-for-the-log" not in str(error.value)


def test_following_ends_when_the_log_of_a_finished_job_stalls(runner, gateway, dirs, monkeypatch, caplog):
    import httpx

    task_run = submit(runner, make_task(dirs))
    wait_until_terminal(runner, task_run)

    def stalled_log(request):
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, json={"data": "", "next_cursor": "0", "eof": False})
        return gateway.handle(request)

    monkeypatch.setattr(RemoteRunner, "transport", httpx.MockTransport(stalled_log))
    monkeypatch.setattr(RemoteRunner, "unreachable_grace_s", 0)
    with caplog.at_level("WARNING"):
        runner.logs(task_run, follow=True, startup_timeout=60, log_timeout=60)
    assert "is incomplete" in caplog.text


def profile_with_default(gateway, default):
    profile = {**gateway.capabilities.profiles[0].model_dump(), "default": default}
    gateway.capabilities = gateway.capabilities.model_copy(update={"profiles": [Profile(**profile)]})


def open_config(**resources):
    return task_models.RemoteExecutionConfig(backend_id="fake", resources=task_models.RemoteResources(**resources))


def template_with_memory(limit="2000Mi", request="1000Mi"):
    template = make_template()
    template.resources = pc_models.Resources(limits={"memory": limit}, requests={"memory": request})
    return template


def test_open_resources_come_from_template_then_profile_default(runner, gateway, dirs):
    profile_with_default(gateway, {"cpus": 1, "memory_mib": 1024, "walltime_s": 1800})
    task_run = submit(runner, make_task(dirs, template=template_with_memory(), config=open_config()))
    resources = gateway.submitted[0].resources
    assert (resources.cpus, resources.memory_mib, resources.walltime_s, resources.gpus) == (1, 2000, 1800, 0)
    assert task_run.config.resources.walltime_s == 1800 and task_run.config.resources.memory_mib == 2000


def test_workflow_values_win(runner, gateway, dirs):
    profile_with_default(gateway, {"cpus": 1, "memory_mib": 1024, "walltime_s": 1800})
    submit(runner, make_task(dirs, template=template_with_memory(), config=open_config(memory_mib=512, walltime_s=60)))
    resources = gateway.submitted[0].resources
    assert (resources.memory_mib, resources.walltime_s) == (512, 60)


def test_without_profile_default_the_contract_defaults_apply(runner, gateway, dirs):
    submit(runner, make_task(dirs, config=open_config()))
    resources = gateway.submitted[0].resources
    assert (resources.cpus, resources.memory_mib, resources.walltime_s, resources.gpus) == (1, 2048, 3600, 0)


def test_template_memory_above_the_profile_maximum_fails_before_staging(runner, gateway, dirs):
    with pytest.raises(CapabilityMismatch, match="memory_mib=40960"):
        submit(runner, make_task(dirs, template=template_with_memory(limit="40Gi"), config=open_config()))
    assert gateway.stagings == {}


@pytest.mark.parametrize(
    "limits,requests,expected",
    [
        ({"memory": "2Gi"}, None, {"memory_mib": 2048}),
        (None, {"memory": "1G"}, {"memory_mib": 954}),
        ({"memory": "1048576"}, None, {"memory_mib": 1}),
        ({"cpu": "500m", "memory": "512Mi"}, None, {"cpus": 1, "memory_mib": 512}),
        ({"cpu": "1.5"}, {"cpu": "1"}, {"cpus": 2}),
        ({"memory": "lots"}, {"memory": "1Gi"}, {}),
        (None, None, {}),
    ],
)
def test_template_resources_are_read_like_kubernetes(limits, requests, expected):
    assert RemoteRunner.template_resources(pc_models.Resources(limits=limits, requests=requests)) == expected
    assert RemoteRunner.template_resources(None) == {}
