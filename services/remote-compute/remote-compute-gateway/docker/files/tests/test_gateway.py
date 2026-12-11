import shutil
import threading

import pytest
from app.providers.base import ProviderError, ProviderStatus
from app.service import Gateway, GatewayError, _image_approved
from conftest import make_config, make_spec, tar_bytes
from fake_provider import FakeProvider
from remote_compute_contract import FailureReason, JobSpec, JobState, scheduler_job_name


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def staged_gateway(tmp_path, provider, clock=None, **config):
    gateway = Gateway(make_config(tmp_path, **config), provider, clock=clock or Clock())
    staging_id = gateway.create_staging().staging_id
    archive = tmp_path / "input.tar"
    archive.write_bytes(tar_bytes({"a.txt": b"alpha"}))
    gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)
    return gateway, staging_id


def submit(gateway, staging_id, key="run-1-checksum", **overrides):
    created, _ = gateway.submit(key, JobSpec(**make_spec(staging_id, **overrides)))
    return created.job_id


def refreshed_status(gateway, job_id):
    gateway.refresh_if_due()
    gateway.finalize_pending()
    return gateway.status(job_id)


def refreshed_logs(gateway, job_id, cursor, max_bytes):
    gateway.refresh_if_due()
    gateway.finalize_pending()
    return gateway.logs(job_id, cursor, max_bytes)


def test_idempotent_submission_calls_the_scheduler_once(tmp_path):
    provider = FakeProvider()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    first = submit(gateway, staging_id)
    created, is_new = gateway.submit("run-1-checksum", JobSpec(**make_spec(gateway.create_staging().staging_id)))
    assert created.job_id == first and not is_new
    assert len(provider.jobs) == 1


def test_scheduler_job_name_contains_no_identifiers(tmp_path):
    names = []

    class Recording(FakeProvider):
        def submit(self, spec, workdir, job_name):
            names.append(job_name)
            return super().submit(spec, workdir, job_name)

    gateway, staging_id = staged_gateway(tmp_path, Recording())
    submit(gateway, staging_id, key="remote-hello-demo-run-1-checksum")
    assert names[0].startswith("kc-") and "checksum" not in names[0] and "run" not in names[0]


def test_walltime_counts_from_start_not_from_queue(tmp_path):
    clock = Clock()
    provider = FakeProvider(states=("QUEUED", "QUEUED", "RUNNING", "RUNNING", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock)
    job_id = submit(gateway, staging_id)

    clock.now += 10_000
    assert refreshed_status(gateway, job_id).state == JobState.QUEUED
    assert refreshed_status(gateway, job_id).state == JobState.RUNNING
    clock.now += 599
    assert refreshed_status(gateway, job_id).state == JobState.RUNNING
    clock.now += 2
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.WALLTIME_EXCEEDED
    assert provider.canceled == [gateway.store.get_job(job_id)["external_job_id"]]


@pytest.mark.parametrize("reason, exit_code", [(FailureReason.NONZERO_EXIT, 1), (FailureReason.OUT_OF_MEMORY, 137)])
def test_failures_keep_their_reason(tmp_path, reason, exit_code):
    provider = FakeProvider(states=("QUEUED", "FAILED"), failure_reason=reason)
    gateway, staging_id = staged_gateway(tmp_path, provider)
    job_id = submit(gateway, staging_id)
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED
    assert status.failure_reason == reason and status.exit_code == exit_code
    manifest = gateway.manifest(job_id)
    assert manifest.state == JobState.FAILED and manifest.outputs == []


def test_missing_output_fails_the_job(tmp_path):
    def remove_output(inputs, outputs, env):
        for directory in outputs.values():
            shutil.rmtree(directory)
        return 0, ""

    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(program=remove_output))
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.OUTPUT_MISSING


def test_jobs_survive_a_gateway_restart(tmp_path):
    provider = FakeProvider()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    job_id = submit(gateway, staging_id)
    restarted = Gateway(make_config(tmp_path), provider)
    assert refreshed_status(restarted, job_id).state == JobState.RUNNING
    assert refreshed_status(restarted, job_id).state == JobState.SUCCEEDED
    assert restarted.manifest(job_id).outputs[0].channel == "result"


@pytest.mark.parametrize(
    "overrides, status_code, message",
    [
        ({"runtime": {"type": "container", "image": "evil.example/x@sha256:" + "a" * 64}}, 403, "not approved"),
        ({"profile": "gpu-default"}, 422, "unknown profile"),
        ({"resources": {"cpus": 64, "memory_mib": 512, "walltime_s": 60, "gpus": 0}}, 422, "cpus=64"),
        ({"resources": {"cpus": 1, "memory_mib": 512, "walltime_s": 60, "gpus": 1}}, 422, "gpus=1"),
        ({"inputs": [{"channel": "other", "mounted_path": "/in"}]}, 400, "not uploaded"),
        ({"backend_id": "other"}, 422, "backend"),
    ],
)
def test_rejected_before_the_scheduler_sees_them(tmp_path, overrides, status_code, message):
    provider = FakeProvider()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    with pytest.raises(GatewayError, match=message) as error:
        submit(gateway, staging_id, **overrides)
    assert error.value.status_code == status_code
    assert provider.jobs == {}


def test_provider_rejection_is_reported(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(reject_images=("registry.example/",)))
    with pytest.raises(GatewayError, match="not runnable") as error:
        submit(gateway, staging_id)
    assert error.value.status_code == 422


def test_staging_can_be_used_by_one_job_only(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider())
    submit(gateway, staging_id, key="first")
    with pytest.raises(GatewayError, match="another job"):
        submit(gateway, staging_id, key="second")


def test_log_paging_is_lossless(tmp_path):
    long_log = "".join(f"line {i}\n" for i in range(500))
    gateway, staging_id = staged_gateway(
        tmp_path,
        FakeProvider(program=lambda inputs, outputs, env: (0, long_log)),
        limits={
            "max_input_bytes": 1024 * 1024,
            "max_log_bytes": 100,
        },
    )
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    refreshed_status(gateway, job_id)
    text, cursor = "", None
    for _ in range(1000):
        chunk = refreshed_logs(gateway, job_id, cursor, max_bytes=10_000)
        assert len(chunk.data) <= 100
        text += chunk.data
        cursor = chunk.next_cursor
        if chunk.eof:
            break
    assert text == long_log


def test_logs_are_not_eof_before_the_job_is_finalized(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(states=("QUEUED", "RUNNING")))
    job_id = submit(gateway, staging_id)
    assert not refreshed_logs(gateway, job_id, None, 1000).eof


def test_expired_staging_areas_are_pruned(tmp_path):
    clock = Clock()
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(), clock=clock, staging_retention_s=60)
    clock.now += 61
    gateway.create_staging()
    assert gateway.store.get_staging(staging_id) is None
    assert not gateway.staging.path(staging_id).exists()


def test_audit_log_links_kaapana_and_scheduler_ids(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider())
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    refreshed_status(gateway, job_id)
    lines = (tmp_path / "data" / "audit.log").read_text().splitlines()
    submitted = next(line for line in lines if '"submitted"' in line)
    assert job_id in submitted and "fake-1" in submitted and '"workflow_run_id": "run-1"' in submitted
    assert any('"finished"' in line for line in lines)
    assert "HASH_ALGO" not in "".join(lines)


def test_abandoned_job_is_canceled_when_its_lease_expires(tmp_path):
    clock = Clock()
    provider = FakeProvider(states=("QUEUED", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=300)
    job_id = submit(gateway, staging_id)

    clock.now += 299
    gateway.expire_leases()
    assert provider.canceled == []
    clock.now += 2
    gateway.expire_leases()
    assert provider.canceled == [gateway.store.get_job(job_id)["external_job_id"]]
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.CANCELED and "lease expired" in status.provider_detail
    lines = (tmp_path / "data" / "audit.log").read_text().splitlines()
    assert any('"lease_expired"' in line and job_id in line for line in lines)


def test_status_requests_renew_the_lease(tmp_path):
    clock = Clock()
    provider = FakeProvider(states=("QUEUED", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=300)
    job_id = submit(gateway, staging_id, resources={"cpus": 1, "memory_mib": 512, "walltime_s": 3600, "gpus": 0})
    for _ in range(5):
        clock.now += 200
        refreshed_status(gateway, job_id)
        gateway.expire_leases()
    assert provider.canceled == []
    assert refreshed_status(gateway, job_id).state == JobState.RUNNING


def test_job_that_finished_unnoticed_keeps_its_result(tmp_path):
    clock = Clock()
    provider = FakeProvider(states=("QUEUED", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=300)
    job_id = submit(gateway, staging_id)
    clock.now += 301
    gateway.expire_leases()
    assert provider.canceled == []
    assert refreshed_status(gateway, job_id).state == JobState.SUCCEEDED
    assert gateway.manifest(job_id).outputs[0].channel == "result"


class SlowOutputs(FakeProvider):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.fetching = threading.Event()
        self.release = threading.Event()
        self.fetches = 0

    def fetch_outputs(self, external_id, workdir, channels):
        self.fetches += 1
        self.fetching.set()
        assert self.release.wait(10)


def finalize_in_background(gateway):
    thread = threading.Thread(target=gateway.finalize_pending)
    thread.start()
    return thread


def test_slow_output_transfer_does_not_block_checks_or_leases(tmp_path):
    clock = Clock()
    provider = SlowOutputs(states=("QUEUED", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=300, status_interval_s=60)
    job_id = submit(gateway, staging_id)
    gateway.refresh_if_due()
    thread = finalize_in_background(gateway)
    assert provider.fetching.wait(10)

    clock.now += 61
    gateway.refresh_if_due()
    gateway.expire_leases()
    assert gateway.status(job_id).state == JobState.QUEUED
    assert provider.canceled == []

    provider.release.set()
    thread.join(10)
    assert gateway.status(job_id).state == JobState.SUCCEEDED
    assert provider.fetches == 1


def test_job_is_finalized_once_however_often_it_is_seen_as_succeeded(tmp_path):
    provider = SlowOutputs(states=("QUEUED", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider, status_interval_s=1)
    job_id = submit(gateway, staging_id)
    gateway.refresh_if_due()
    thread = finalize_in_background(gateway)
    assert provider.fetching.wait(10)
    gateway.refresh_jobs()
    gateway.refresh_jobs()
    provider.release.set()
    thread.join(10)
    gateway.finalize_pending()
    assert provider.fetches == 1
    assert gateway.status(job_id).state == JobState.SUCCEEDED


def test_job_canceled_during_the_transfer_stays_canceled(tmp_path):
    provider = SlowOutputs(states=("QUEUED", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider)
    job_id = submit(gateway, staging_id)
    gateway.refresh_if_due()
    thread = finalize_in_background(gateway)
    assert provider.fetching.wait(10)
    gateway.cancel(job_id)
    provider.release.set()
    thread.join(10)
    assert gateway.status(job_id).state == JobState.CANCELED


def test_lease_can_be_disabled(tmp_path):
    clock = Clock()
    provider = FakeProvider(states=("QUEUED", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=None)
    submit(gateway, staging_id)
    clock.now += 30 * 24 * 3600
    gateway.expire_leases()
    assert provider.canceled == []
    assert gateway.capabilities().lease_s is None


def test_lease_starts_when_a_slow_submission_ends(tmp_path):
    clock = Clock()

    class SlowTransfer(FakeProvider):
        def submit(self, spec, workdir, job_name):
            clock.now += 1000
            gateway.housekeeping()
            return super().submit(spec, workdir, job_name)

    provider = SlowTransfer(states=("QUEUED", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, lease_s=300)
    job_id = submit(gateway, staging_id)
    assert gateway.store.get_job(job_id)["state"] == JobState.QUEUED.value
    assert provider.canceled == [] and provider.abandoned == []

    clock.now += 299
    gateway.housekeeping()
    assert provider.canceled == []
    clock.now += 2
    gateway.housekeeping()
    assert provider.canceled == [gateway.store.get_job(job_id)["external_job_id"]]


def test_job_canceled_during_its_submission_is_canceled_on_the_scheduler(tmp_path):
    class CanceledMeanwhile(FakeProvider):
        def submit(self, spec, workdir, job_name):
            gateway.cancel(gateway.store.get_job_by_key("run-1-checksum")["job_id"])
            return super().submit(spec, workdir, job_name)

    provider = CanceledMeanwhile(states=("QUEUED", "RUNNING"))
    gateway, staging_id = staged_gateway(tmp_path, provider)
    created, _ = gateway.submit("run-1-checksum", JobSpec(**make_spec(staging_id)))
    assert created.state == JobState.CANCELED
    assert provider.canceled == [created.external_job_id]


def test_submission_cut_off_by_a_restart_is_failed_and_removed(tmp_path):
    class Crash(FakeProvider):
        def submit(self, spec, workdir, job_name):
            raise KeyboardInterrupt

    gateway, staging_id = staged_gateway(tmp_path, Crash())
    with pytest.raises(KeyboardInterrupt):
        submit(gateway, staging_id)

    provider = FakeProvider()
    restarted = Gateway(gateway.config, provider, clock=gateway.clock)
    restarted.housekeeping()
    job = restarted.store.get_job_by_key("run-1-checksum")
    assert job["state"] == JobState.FAILED.value and job["failure_reason"] == FailureReason.PROVIDER_ERROR.value
    assert provider.abandoned == [scheduler_job_name("run-1-checksum")]
    restarted.housekeeping()
    assert provider.abandoned == [scheduler_job_name("run-1-checksum")]


def test_running_submission_is_not_mistaken_for_an_interrupted_one(tmp_path):
    class Watching(FakeProvider):
        def submit(self, spec, workdir, job_name):
            gateway.abandon_interrupted_submissions()
            return super().submit(spec, workdir, job_name)

    provider = Watching()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    job_id = submit(gateway, staging_id)
    assert provider.abandoned == []
    assert gateway.store.get_job(job_id)["state"] == JobState.QUEUED.value


def test_symlink_in_an_output_fails_the_job_instead_of_hanging(tmp_path):
    def write_symlink(inputs, outputs, env):
        (outputs["result"] / "link").symlink_to("/etc/hostname")
        return 0, ""

    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(program=write_symlink))
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.STAGING_FAILED
    gateway.delete_staging(staging_id)


def test_unexpected_provider_error_ends_the_job(tmp_path):
    class Crashing(FakeProvider):
        def submit(self, spec, workdir, job_name):
            raise OSError("docker: command not found")

    gateway, staging_id = staged_gateway(tmp_path, Crashing())
    with pytest.raises(GatewayError) as error:
        submit(gateway, staging_id)
    assert error.value.status_code == 503
    job = gateway.store.get_job_by_key("run-1-checksum")
    assert job["state"] == JobState.FAILED.value and job["failure_reason"] == FailureReason.PROVIDER_ERROR.value


def test_unreachable_scheduler_reports_unknown(tmp_path):
    class Unreachable(FakeProvider):
        def status(self, external_id):
            raise ProviderError("ssh: connect to host worker.example: timed out")

    gateway, staging_id = staged_gateway(tmp_path, Unreachable())
    job_id = submit(gateway, staging_id)
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.UNKNOWN and "timed out" in status.provider_detail


def test_stale_check_does_not_overwrite_a_cancellation(tmp_path):
    class AlwaysRunning(FakeProvider):
        def status(self, external_id):
            return ProviderStatus(state=JobState.RUNNING)

    gateway, staging_id = staged_gateway(tmp_path, AlwaysRunning())
    job_id = submit(gateway, staging_id)
    stale = gateway.store.get_job(job_id)
    gateway.cancel(job_id)
    gateway._refresh(stale)
    assert gateway.store.get_job(job_id)["state"] == JobState.CANCELED.value


@pytest.mark.parametrize(
    "image, approved",
    [
        ("registry.example/kaapana/remote-hello@sha256:" + "a" * 64, True),
        ("registry.example/kaapana@sha256:" + "a" * 64, True),
        ("registry.example/kaapana-other/remote-hello@sha256:" + "a" * 64, False),
        ("registry.example:5000/kaapana/remote-hello@sha256:" + "a" * 64, False),
    ],
)
def test_image_prefixes_match_whole_repository_paths(image, approved):
    assert _image_approved(image, ["registry.example/kaapana"]) is approved
    assert _image_approved(image, ["registry.example/kaapana/"]) is approved


def test_upload_that_is_not_a_tar_is_rejected(tmp_path):
    gateway, _ = staged_gateway(tmp_path, FakeProvider())
    staging_id = gateway.create_staging().staging_id
    archive = tmp_path / "not.tar"
    archive.write_bytes(b"this is not a tar archive" * 100)
    with pytest.raises(GatewayError, match="not a tar archive") as error:
        gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)
    assert error.value.status_code == 400
    assert gateway.staging.input_channels(staging_id) == []


def test_failed_upload_is_not_counted_as_a_channel(tmp_path, monkeypatch):
    import app.staging

    gateway, _ = staged_gateway(tmp_path, FakeProvider())
    staging_id = gateway.create_staging().staging_id

    def half_written(archive, target, max_bytes=None):
        target.mkdir(parents=True)
        (target / "partial.txt").write_text("half")
        raise OSError("disk full")

    monkeypatch.setattr(app.staging, "safe_extract", half_written)
    archive = tmp_path / "input.tar"
    archive.write_bytes(tar_bytes({"a.txt": b"alpha"}))
    with pytest.raises(OSError):
        gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)
    assert gateway.staging.input_channels(staging_id) == []


def test_input_limit_holds_for_all_channels_together(tmp_path):
    limits = {"max_input_bytes": 8, "max_log_bytes": 1000}
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(), limits=limits)
    archive = tmp_path / "more.tar"
    archive.write_bytes(tar_bytes({"b.txt": b"bravo"}))
    with pytest.raises(GatewayError) as error:
        gateway.upload_input(staging_id, "more", archive, "unused", archive.stat().st_size)
    assert error.value.status_code == 413
    gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)


def test_housekeeping_prunes_without_new_requests(tmp_path):
    clock = Clock()
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider(), clock=clock, staging_retention_s=60)
    clock.now += 61
    gateway.housekeeping()
    assert gateway.store.get_staging(staging_id) is None


@pytest.mark.parametrize("where", ["fetch", "archive"])
def test_disk_error_while_collecting_outputs_fails_the_job(tmp_path, monkeypatch, where):
    provider = FakeProvider()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    if where == "fetch":
        monkeypatch.setattr(provider, "fetch_outputs", lambda *args: (_ for _ in ()).throw(OSError(28, "No space")))
    else:
        monkeypatch.setattr(
            gateway.staging, "archive_output", lambda *args: (_ for _ in ()).throw(PermissionError("denied"))
        )
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.STAGING_FAILED
    gateway.delete_staging(staging_id)
    assert not gateway.staging.path(staging_id).is_dir()


def test_failing_cancel_still_ends_the_job(tmp_path):
    class Unreachable(FakeProvider):
        def status(self, external_id):
            return ProviderStatus(state=JobState.RUNNING)

        def cancel(self, external_id):
            raise ProviderError("bkill failed: timed out")

    clock = Clock()
    gateway, staging_id = staged_gateway(tmp_path, Unreachable(), clock=clock)
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    clock.now += 601
    status = refreshed_status(gateway, job_id)
    assert status.state == JobState.FAILED and status.failure_reason == FailureReason.WALLTIME_EXCEEDED
    assert "canceling failed" in status.provider_detail

    other_id = submit(gateway, gateway_stage(gateway, tmp_path), key="run-2-checksum")
    status = gateway.cancel(other_id)
    assert status.state == JobState.CANCELED and "timed out" in status.provider_detail


def gateway_stage(gateway, tmp_path):
    staging_id = gateway.create_staging().staging_id
    archive = tmp_path / "input.tar"
    gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)
    return staging_id


def test_submission_with_unknown_outcome_removes_what_it_left(tmp_path):
    class LostAnswer(FakeProvider):
        def submit(self, spec, workdir, job_name):
            raise ProviderError("bsub failed: Connection reset by peer")

        def abandon(self, job_name):
            super().abandon(job_name)
            if len(self.abandoned) == 1:
                raise ProviderError("ssh: connect to host worker.example: timed out")

    provider = LostAnswer()
    gateway, staging_id = staged_gateway(tmp_path, provider)
    with pytest.raises(GatewayError):
        submit(gateway, staging_id)
    job = gateway.store.get_job_by_key("run-1-checksum")
    assert job["state"] == JobState.FAILED.value and job["external_job_id"] is None

    gateway.delete_staging(staging_id)
    assert provider.abandoned == [scheduler_job_name("run-1-checksum")] * 2
    assert provider.cleaned_up == []


def test_staging_stays_when_the_scheduler_files_cannot_be_removed(tmp_path):
    class Unreachable(FakeProvider):
        def cleanup(self, external_id):
            raise ProviderError("ssh: connect to host worker.example: timed out")

    clock = Clock()
    gateway, staging_id = staged_gateway(tmp_path, Unreachable(), clock=clock)
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    refreshed_status(gateway, job_id)
    with pytest.raises(GatewayError) as error:
        gateway.delete_staging(staging_id)
    assert error.value.status_code == 503
    clock.now += gateway.config.staging_retention_s + 1
    gateway.prune_expired()
    assert gateway.staging.path(staging_id).is_dir()


def test_deleting_the_staging_area_deletes_its_job(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider())
    job_id = submit(gateway, staging_id)
    refreshed_status(gateway, job_id)
    assert refreshed_status(gateway, job_id).state == JobState.SUCCEEDED
    gateway.delete_staging(staging_id)
    assert gateway.store.get_job(job_id) is None
    with pytest.raises(GatewayError) as error:
        gateway.status(job_id)
    assert error.value.status_code == 404
    last = (tmp_path / "data" / "audit.log").read_text().splitlines()[-1]
    assert '"staging_deleted"' in last and job_id in last


def test_failed_job_insert_leaves_no_transaction_open(tmp_path):
    import sqlite3

    from app.store import JobStore

    store = JobStore(tmp_path / "gateway.sqlite")
    store.create_staging("stg_1", 0.0, 1.0)
    with pytest.raises(sqlite3.OperationalError):
        store.insert_job({"job_id": "job_1", "staging_id": "stg_1", "no_such_column": 1})
    assert not store._db.in_transaction


def test_data_dir_is_private(tmp_path):
    gateway, _ = staged_gateway(tmp_path, FakeProvider())
    assert gateway.config.data_dir.stat().st_mode & 0o777 == 0o700


def test_invalid_log_cursor_is_a_validation_error(tmp_path):
    gateway, staging_id = staged_gateway(tmp_path, FakeProvider())
    job_id = submit(gateway, staging_id)
    for cursor in ("abc", "-5", "1e3", "٣"):
        with pytest.raises(GatewayError) as error:
            refreshed_logs(gateway, job_id, cursor, 100)
        assert error.value.status_code == 400


class Counting(FakeProvider):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.status_calls, self.log_calls = [], []

    def statuses(self, external_ids):
        self.status_calls.append(list(external_ids))
        return super().statuses(external_ids)

    def read_logs(self, requests, max_bytes):
        self.log_calls.append([external_id for external_id, _, _ in requests])
        return super().read_logs(requests, max_bytes)


def test_requests_never_reach_the_scheduler(tmp_path):
    clock = Clock()
    provider = Counting(states=("QUEUED", "RUNNING", "RUNNING", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, status_interval_s=60)
    job_id = submit(gateway, staging_id)
    for _ in range(10):
        gateway.status(job_id)
        gateway.logs(job_id, None, 100)
    assert provider.status_calls == [] and provider.log_calls == []


def test_checks_reach_the_scheduler_at_most_once_per_interval(tmp_path):
    clock = Clock()
    provider = Counting(states=("QUEUED", "RUNNING", "RUNNING", "SUCCEEDED"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, status_interval_s=60)
    job_id = submit(gateway, staging_id)
    gateway.refresh_if_due()
    gateway.refresh_if_due()
    assert len(provider.status_calls) == 1
    clock.now += 59
    gateway.refresh_if_due()
    assert len(provider.status_calls) == 1
    clock.now += 1
    gateway.refresh_if_due()
    assert gateway.status(job_id).state == JobState.RUNNING
    assert len(provider.status_calls) == 2


def test_one_check_covers_all_unfinished_jobs(tmp_path):
    provider = Counting(states=("QUEUED", "RUNNING"))
    gateway = Gateway(make_config(tmp_path), provider, clock=Clock())
    job_ids = []
    for index in range(3):
        staging_id = gateway.create_staging().staging_id
        archive = tmp_path / f"input-{index}.tar"
        archive.write_bytes(tar_bytes({"a.txt": b"alpha"}))
        gateway.upload_input(staging_id, "data", archive, "unused", archive.stat().st_size)
        job_ids.append(submit(gateway, staging_id, key=f"run-{index}"))
    gateway.refresh_jobs()
    assert len(provider.status_calls) == 1 and len(provider.status_calls[0]) == 3
    assert len(provider.log_calls) == 1 and len(provider.log_calls[0]) == 3
    assert {refreshed_status(gateway, job_id).state for job_id in job_ids} == {JobState.RUNNING}


def test_logs_come_from_the_gateways_copy(tmp_path):
    clock = Clock()
    provider = Counting(program=lambda inputs, outputs, env: (0, "hashed 1 files\n"))
    gateway, staging_id = staged_gateway(tmp_path, provider, clock=clock, status_interval_s=60)
    job_id = submit(gateway, staging_id)
    for _ in range(3):
        refreshed_status(gateway, job_id)
        clock.now += 60
    reads = len(provider.log_calls)
    for _ in range(5):
        chunk = gateway.logs(job_id, None, 1000)
    assert chunk.data == "hashed 1 files\n" and chunk.eof
    assert len(provider.log_calls) == reads
    assert (tmp_path / "data" / "logs" / f"{job_id}.log").read_text() == "hashed 1 files\n"
    gateway.delete_staging(staging_id)
    assert not (tmp_path / "data" / "logs" / f"{job_id}.log").exists()


def test_status_carries_the_schedulers_details(tmp_path):
    class Waiting(FakeProvider):
        def status(self, external_id):
            return ProviderStatus(state=JobState.QUEUED, provider_state="PEND", detail="queue short: user limit")

    gateway, staging_id = staged_gateway(tmp_path, Waiting())
    status = refreshed_status(gateway, submit(gateway, staging_id))
    assert status.provider_state == "PEND" and status.provider_detail == "queue short: user limit"


def test_overlong_log_is_cut_with_a_note(tmp_path):
    gateway, staging_id = staged_gateway(
        tmp_path,
        FakeProvider(program=lambda inputs, outputs, env: (0, "ü" * 3000)),
        max_job_log_bytes=1024,
    )
    job_id = submit(gateway, staging_id)
    text, cursor = "", None
    for _ in range(100):
        chunk = refreshed_logs(gateway, job_id, cursor, 10_000)
        text, cursor = text + chunk.data, chunk.next_cursor
        if chunk.eof:
            break
    assert chunk.eof and text.startswith("ü" * 500) and text.endswith("log truncated after 1024 bytes]\n")
    assert "�" not in text


def test_profile_default_is_configured_and_reported(tmp_path):
    profile = {
        "name": "cpu-default",
        "max": {"cpus": 4, "memory_mib": 8192, "walltime_s": 3600, "gpus": 0},
        "default": {"cpus": 1, "memory_mib": 2048, "walltime_s": 1800},
    }
    gateway = Gateway(make_config(tmp_path, profiles=[profile]), FakeProvider())
    assert gateway.capabilities().profile("cpu-default").default.walltime_s == 1800


def test_profile_default_above_its_maximum_is_refused(tmp_path):
    profile = {
        "name": "cpu-default",
        "max": {"cpus": 4, "memory_mib": 8192, "walltime_s": 600, "gpus": 0},
        "default": {"walltime_s": 1800},
    }
    with pytest.raises(ValueError, match="walltime_s=1800 > 600"):
        make_config(tmp_path, profiles=[profile])


def test_provider_health_is_reused_for_a_minute(tmp_path):
    class CountingProvider(FakeProvider):
        checks = 0

        def healthy(self):
            self.checks += 1
            return self.checks == 1

    clock, provider = Clock(), CountingProvider()
    gateway = Gateway(make_config(tmp_path), provider, clock=clock)
    assert gateway.provider_healthy() is True
    clock.now += 59
    assert gateway.provider_healthy() is True
    assert provider.checks == 1
    clock.now += 2
    assert gateway.provider_healthy() is False
    assert provider.checks == 2
