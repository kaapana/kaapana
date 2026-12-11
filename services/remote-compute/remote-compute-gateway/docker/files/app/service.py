import logging
import tarfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Callable, Deque, Dict, Optional, Set, Tuple

from remote_compute_contract import (
    API_VERSION,
    Capabilities,
    CapabilityMismatch,
    ErrorCode,
    FailureReason,
    JobCreated,
    JobSpec,
    JobState,
    JobStatus,
    LogChunk,
    Manifest,
    StagingCreated,
    UploadResult,
    check_against_capabilities,
    scheduler_job_name,
)
from remote_compute_contract.archive import ArchiveTooLarge, UnsafeArchive

from app.audit import AuditLog
from app.config import GatewayConfig
from app.providers.base import InvalidCursor, ProviderError, ProviderStatus, SchedulerProvider, chunk_end, parse_offset
from app.staging import StagingAreas
from app.store import DuplicateKey, JobStore, StagingTaken

logger = logging.getLogger(__name__)

STAGING_MODE = "gateway-transfer"
LOG_TRUNCATED = "\n[remote-compute gateway: log truncated after {limit} bytes]\n"
HEALTH_CACHE_S = 60


class GatewayError(Exception):
    def __init__(self, status_code: int, code: ErrorCode, message: str, details: Optional[Dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def _repository(image: str) -> str:
    name = image.split("@", 1)[0]
    head, _, last = name.rpartition("/")
    last = last.split(":", 1)[0]
    return f"{head}/{last}" if head else last


def _image_approved(image: str, prefixes) -> bool:
    repository = _repository(image)
    return any(repository == p.rstrip("/") or repository.startswith(p.rstrip("/") + "/") for p in prefixes)


def _timestamp(value: Optional[float]):
    return None if value is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


class Gateway:
    """
    Scheduler-independent part of the gateway: validation, idempotency, staging, walltime enforcement,
    manifests and auditing. The SchedulerProvider only translates to the local scheduler.
    """

    def __init__(
        self,
        config: GatewayConfig,
        provider: SchedulerProvider,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.provider = provider
        self.clock = clock
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)
        self.store = JobStore(config.data_dir / "gateway.sqlite")
        self.staging = StagingAreas(config.data_dir / "staging")
        self.audit = AuditLog(config.data_dir / "audit.log")
        self.log_dir = config.data_dir / "logs"
        self.log_dir.mkdir(exist_ok=True)
        self._refreshed_at: Optional[float] = None
        self._health: Optional[Tuple[float, bool]] = None
        self._refresh_lock = threading.Lock()
        self._submitting: Set[str] = set()
        self._submitting_lock = threading.Lock()
        self._finalizing: Set[str] = set()
        self._to_finalize: Deque[str] = deque()
        self._finalize_lock = threading.Lock()

    def capabilities(self) -> Capabilities:
        return Capabilities(
            api_version=API_VERSION,
            backend_id=self.config.backend_id,
            profiles=self.config.profiles,
            staging_modes=[STAGING_MODE],
            limits=self.config.limits,
            lease_s=self.config.lease_s,
        )

    def provider_healthy(self) -> bool:
        """
        Return whether the provider reaches its scheduler. The answer is reused for HEALTH_CACHE_S seconds,
        so health checks don't reach the scheduler more often than that.
        """
        now = self.clock()
        if self._health is None or not 0 <= now - self._health[0] < HEALTH_CACHE_S:
            self._health = (now, self.provider.healthy())
        return self._health[1]

    def create_staging(self) -> StagingCreated:
        self.prune_expired()
        now = self.clock()
        staging_id = f"stg_{uuid.uuid4().hex}"
        expires_at = now + self.config.staging_retention_s
        self.staging.create(staging_id)
        self.store.create_staging(staging_id, now, expires_at)
        return StagingCreated(staging_id=staging_id, expires_at=_timestamp(expires_at))

    def _staging_or_404(self, staging_id: str) -> Dict:
        staging = self.store.get_staging(staging_id)
        if staging is None:
            raise GatewayError(404, ErrorCode.NOT_FOUND, f"unknown staging area {staging_id}")
        return staging

    def upload_input(self, staging_id: str, channel: str, archive: Path, sha256: str, size_bytes: int) -> UploadResult:
        staging = self._staging_or_404(staging_id)
        if staging["job_id"] is not None:
            raise GatewayError(409, ErrorCode.VALIDATION_FAILED, "staging area already belongs to a submitted job")
        remaining = self.config.limits.max_input_bytes - self.staging.input_bytes(staging_id, exclude=channel)
        try:
            file_count = self.staging.store_input(staging_id, channel, archive, max(remaining, 0))
        except ArchiveTooLarge as error:
            raise GatewayError(413, ErrorCode.TOO_LARGE, str(error)) from error
        except UnsafeArchive as error:
            raise GatewayError(400, ErrorCode.VALIDATION_FAILED, str(error)) from error
        except tarfile.TarError as error:
            raise GatewayError(
                400, ErrorCode.VALIDATION_FAILED, f"input channel {channel} is not a tar archive: {error}"
            ) from error
        return UploadResult(channel=channel, size_bytes=size_bytes, sha256=sha256, file_count=file_count)

    def delete_staging(self, staging_id: str) -> None:
        staging = self._staging_or_404(staging_id)
        if staging["job_id"]:
            job = self.store.get_job(staging["job_id"])
            if job and not JobState(job["state"]).is_terminal:
                raise GatewayError(409, ErrorCode.VALIDATION_FAILED, "the job using this staging area is still running")
            try:
                if job and job["external_job_id"]:
                    self.provider.cleanup(job["external_job_id"])
                elif job:
                    self.provider.abandon(scheduler_job_name(job["idempotency_key"]))
            except ProviderError as error:
                raise GatewayError(
                    503, ErrorCode.PROVIDER_UNAVAILABLE, f"the job's files on the scheduler can't be removed: {error}"
                ) from error
            self._log_path(staging["job_id"]).unlink(missing_ok=True)
        self.staging.delete(staging_id)
        self.store.delete_staging(staging_id)
        self.audit.record("staging_deleted", staging_id=staging_id, job_id=staging["job_id"])

    def housekeeping(self) -> None:
        """
        Periodic work that must not depend on Kaapana sending requests: interrupted submissions, leases and
        staging retention.
        """
        self.abandon_interrupted_submissions()
        self.expire_leases()
        self.prune_expired()

    def abandon_interrupted_submissions(self) -> None:
        """
        Fail every unfinished job without a scheduler job id whose submission isn't running any more, e.g. because
        the gateway restarted during it, and remove whatever the submission may have left on the scheduler.
        """
        unfinished = [state.value for state in JobState if not state.is_terminal]
        for listed in self.store.jobs_in_states(unfinished):
            if listed["external_job_id"] or self._is_submitting(listed["job_id"]):
                continue
            job = self.store.get_job(listed["job_id"])
            if job["external_job_id"] or JobState(job["state"]).is_terminal:
                continue
            try:
                self.provider.abandon(scheduler_job_name(job["idempotency_key"]))
            except Exception as error:
                logger.warning(f"Removing what the interrupted submission of {job['job_id']} left failed: {error}")
                continue
            update = {
                "state": JobState.FAILED.value,
                "failure_reason": FailureReason.PROVIDER_ERROR.value,
                "provider_detail": "the gateway stopped during the submission",
                "finished_at": self.clock(),
            }
            if self.store.update_job(job["job_id"], if_state=job["state"], **update):
                self.audit.record(
                    "submit_interrupted", self._audit_view(job, JobSpec.model_validate_json(job["spec_json"]))
                )

    def prune_expired(self) -> None:
        for staging_id in self.store.expired_stagings(self.clock()):
            try:
                self.delete_staging(staging_id)
            except GatewayError as error:
                logger.info(f"Keeping expired staging {staging_id}: {error.message}")

    def _validate(self, spec: JobSpec) -> None:
        try:
            check_against_capabilities(spec, self.capabilities(), STAGING_MODE)
        except CapabilityMismatch as error:
            raise GatewayError(422, ErrorCode.UNSUPPORTED, str(error), {"problems": error.problems}) from error
        if not _image_approved(spec.runtime.image, self.config.allowed_image_prefixes):
            raise GatewayError(403, ErrorCode.FORBIDDEN, f"image {spec.runtime.image} is not approved")
        try:
            self.provider.validate(spec)
        except ProviderError as error:
            raise GatewayError(422, ErrorCode.UNSUPPORTED, str(error)) from error

        staging = self._staging_or_404(spec.staging_id)
        if staging["job_id"] is not None:
            raise GatewayError(409, ErrorCode.VALIDATION_FAILED, "staging area already belongs to another job")
        missing = {b.channel for b in spec.inputs} - set(self.staging.input_channels(spec.staging_id))
        if missing:
            raise GatewayError(400, ErrorCode.VALIDATION_FAILED, f"input channels not uploaded: {sorted(missing)}")

    def submit(self, idempotency_key: str, spec: JobSpec):
        """
        Submit spec once per idempotency key.

        Returns (JobCreated, created). A repeated request with the same key and body returns the original job
        with created False; the same key with a different body is a conflict.
        """
        digest = spec.digest()
        existing = self.store.get_job_by_key(idempotency_key)
        if existing is not None:
            return self._repeat(existing, digest), False

        self._validate(spec)
        now = self.clock()
        job = {
            "job_id": f"job_{uuid.uuid4().hex}",
            "idempotency_key": idempotency_key,
            "spec_digest": digest,
            "spec_json": spec.model_dump_json(),
            "staging_id": spec.staging_id,
            "state": JobState.QUEUED.value,
            "submitted_at": now,
            "last_seen_at": now,
        }
        with self._submitting_lock:
            self._submitting.add(job["job_id"])
        try:
            return self._insert_and_submit(job, spec, digest)
        finally:
            with self._submitting_lock:
                self._submitting.discard(job["job_id"])

    def _insert_and_submit(self, job: Dict, spec: JobSpec, digest: str):
        idempotency_key = job["idempotency_key"]
        try:
            self.store.insert_job(job)
        except DuplicateKey:
            return self._repeat(self.store.get_job_by_key(idempotency_key), digest), False
        except StagingTaken:
            raise GatewayError(409, ErrorCode.VALIDATION_FAILED, "staging area already belongs to another job")

        self.staging.prepare_outputs(spec.staging_id, [b.channel for b in spec.outputs])
        job_name = scheduler_job_name(idempotency_key)
        try:
            external_id = self.provider.submit(spec, self.staging.path(spec.staging_id), job_name)
        except Exception as error:
            self.store.update_job(
                job["job_id"],
                state=JobState.FAILED.value,
                failure_reason=FailureReason.PROVIDER_ERROR.value,
                provider_detail=str(error)[:1000],
                finished_at=self.clock(),
            )
            self.audit.record("submit_failed", self._audit_view(job, spec), error=str(error)[:1000])
            self._abandon(job_name)
            raise GatewayError(503, ErrorCode.PROVIDER_UNAVAILABLE, "the scheduler rejected the job") from error
        self.store.update_job(job["job_id"], external_job_id=external_id, last_seen_at=self.clock())
        job["external_job_id"] = external_id
        self.audit.record(
            "submitted", self._audit_view(job, spec), job_name=job_name, profile=spec.profile, image=spec.runtime.image
        )
        current = self.store.get_job(job["job_id"])
        if JobState(current["state"]).is_terminal:
            try:
                self.provider.cancel(external_id)
            except ProviderError as error:
                logger.warning(f"Job {job['job_id']} was canceled during its submission, canceling it failed: {error}")
        return self._created(current), True

    def _is_submitting(self, job_id: str) -> bool:
        with self._submitting_lock:
            return job_id in self._submitting

    def _repeat(self, job: Dict, digest: str) -> JobCreated:
        if job["spec_digest"] != digest:
            raise GatewayError(409, ErrorCode.IDEMPOTENCY_CONFLICT, "same idempotency key, different request")
        return self._created(job)

    def _created(self, job: Dict) -> JobCreated:
        return JobCreated(
            job_id=job["job_id"],
            state=JobState(job["state"]),
            backend_id=self.config.backend_id,
            external_job_id=job["external_job_id"],
            staging_id=job["staging_id"],
            created_at=_timestamp(job["submitted_at"]),
        )

    def _abandon(self, job_name: str) -> None:
        try:
            self.provider.abandon(job_name)
        except Exception as error:
            logger.warning(f"Removing what the failed submission {job_name} left failed, retrying later: {error}")

    def _audit_view(self, job: Dict, spec: JobSpec) -> Dict:
        return {**job, "kaapana": spec.kaapana.model_dump()}

    def _job_or_404(self, job_id: str) -> Dict:
        job = self.store.get_job(job_id)
        if job is None:
            raise GatewayError(404, ErrorCode.NOT_FOUND, f"unknown job {job_id}")
        return job

    def status(self, job_id: str) -> JobStatus:
        """
        Return the job's state as of the last check of the scheduler. Renews the job's lease.
        """
        job = self._job_or_404(job_id)
        self.store.update_job(job_id, last_seen_at=self.clock())
        return JobStatus(
            job_id=job["job_id"],
            state=JobState(job["state"]),
            backend_id=self.config.backend_id,
            external_job_id=job["external_job_id"],
            submitted_at=_timestamp(job["submitted_at"]),
            started_at=_timestamp(job["started_at"]),
            finished_at=_timestamp(job["finished_at"]),
            exit_code=job["exit_code"],
            failure_reason=job["failure_reason"],
            provider_state=job["provider_state"],
            provider_detail=job["provider_detail"],
        )

    def refresh_if_due(self) -> None:
        """
        Check all unfinished jobs with the scheduler, unless that happened less than status_interval_s ago or is
        happening right now. Only the periodic check calls this; Kaapana's requests are answered from the stored state.
        """
        if self._refreshed_at is not None and self.clock() - self._refreshed_at < self.config.status_interval_s:
            return
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            if self._refreshed_at is not None and self.clock() - self._refreshed_at < self.config.status_interval_s:
                return
            self._refreshed_at = self.clock()
            self.refresh_jobs()
        finally:
            self._refresh_lock.release()

    def refresh_jobs(self) -> None:
        """
        Ask the scheduler once about all unfinished jobs, then read the new log output of all running and
        just finished jobs. Jobs that succeeded wait for finalize_pending, because fetching their outputs can take long.
        """
        unfinished = [
            job
            for job in self.store.jobs_in_states([state.value for state in JobState if not state.is_terminal])
            if job["external_job_id"]
        ]
        if unfinished:
            missing = ProviderStatus(state=JobState.UNKNOWN, detail="the scheduler returned no status")
            try:
                statuses = self.provider.statuses([job["external_job_id"] for job in unfinished])
            except Exception as error:
                logger.exception("Checking the jobs with the scheduler failed")
                statuses, missing = {}, ProviderStatus(state=JobState.UNKNOWN, detail=str(error)[:500])
            checked = [(job, statuses.get(job["external_job_id"], missing)) for job in unfinished]
            for job, status in checked:
                try:
                    self._apply(job, status)
                except Exception:
                    logger.exception(f"Updating job {job['job_id']} failed")
        self._collect_logs()

    def _refresh(self, job: Dict) -> None:
        status = self.provider.statuses([job["external_job_id"]]).get(job["external_job_id"])
        self._apply(job, status or ProviderStatus(state=JobState.UNKNOWN, detail="the scheduler returned no status"))

    def _apply(self, job: Dict, status: ProviderStatus) -> None:
        spec = JobSpec.model_validate_json(job["spec_json"])
        now = self.clock()
        update = {"provider_state": status.provider_state, "provider_detail": status.detail}

        if status.state == JobState.RUNNING:
            started_at = job["started_at"] or now
            update["started_at"] = started_at
            if now - started_at > spec.resources.walltime_s:
                try:
                    self.provider.cancel(job["external_job_id"])
                except ProviderError as error:
                    update["provider_detail"] = f"walltime exceeded, canceling failed: {error}"[:1000]
                update.update(
                    state=JobState.FAILED.value,
                    failure_reason=FailureReason.WALLTIME_EXCEEDED.value,
                    finished_at=now,
                )
                if self.store.update_job(job["job_id"], if_state=job["state"], **update):
                    self.audit.record("walltime_exceeded", self._audit_view(job, spec))
                return

        if status.state == JobState.SUCCEEDED:
            update["started_at"] = job["started_at"] or now
            update["provider_detail"] = "fetching the outputs"
            if self.store.update_job(job["job_id"], if_state=job["state"], **update):
                self._queue_finalize(job["job_id"])
            return
        if status.state.is_terminal:
            update.update(
                state=status.state.value,
                exit_code=status.exit_code,
                failure_reason=status.failure_reason.value if status.failure_reason else None,
                finished_at=now,
            )
        else:
            update["state"] = status.state.value

        changed = self.store.update_job(job["job_id"], if_state=job["state"], **update)
        if changed and JobState(update["state"]).is_terminal:
            self.audit.record(
                "finished", self._audit_view(job, spec), state=update["state"], exit_code=update.get("exit_code")
            )

    def _log_path(self, job_id: str) -> Path:
        return self.log_dir / f"{job_id}.log"

    def _collect_logs(self) -> None:
        jobs = self.store.jobs_with_unread_logs()
        if not jobs:
            return
        requests = [(job["external_job_id"], job["log_cursor"], JobState(job["state"]).is_terminal) for job in jobs]
        try:
            chunks = self.provider.read_logs(requests, self.config.limits.max_log_bytes)
        except Exception:
            logger.exception("Reading the job logs failed")
            return
        for job in jobs:
            chunk = chunks.get(job["external_job_id"])
            if chunk is None:
                continue
            path = self._log_path(job["job_id"])
            size = path.stat().st_size if path.exists() else 0
            data = chunk.data.encode("utf-8")
            complete = chunk.eof and JobState(job["state"]).is_terminal
            if size + len(data) > self.config.max_job_log_bytes:
                keep = chunk_end(data, 0, max(self.config.max_job_log_bytes - size, 0))
                data = data[:keep] + LOG_TRUNCATED.format(limit=self.config.max_job_log_bytes).encode("utf-8")
                complete = True
            try:
                with path.open("ab") as log:
                    log.write(data)
            except OSError:
                logger.exception(f"Storing the log of job {job['job_id']} failed")
                continue
            self.store.update_job(job["job_id"], log_cursor=chunk.next_cursor, log_complete=int(complete))

    def _queue_finalize(self, job_id: str) -> None:
        with self._finalize_lock:
            if job_id not in self._finalizing:
                self._finalizing.add(job_id)
                self._to_finalize.append(job_id)

    def finalize_pending(self) -> None:
        """
        Fetch the outputs of the jobs the scheduler reported as succeeded and mark them finished. This runs apart from
        the check of the jobs, so a long transfer holds up neither the other jobs' checks nor the expiry of leases.
        """
        finished = False
        while True:
            with self._finalize_lock:
                if not self._to_finalize:
                    break
                job_id = self._to_finalize.popleft()
            try:
                finished |= self._finalize_job(job_id)
            except Exception:
                logger.exception(f"Finishing job {job_id} failed")
            finally:
                with self._finalize_lock:
                    self._finalizing.discard(job_id)
        if finished:
            with self._refresh_lock:
                self._collect_logs()

    def _finalize_job(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        if job is None or JobState(job["state"]).is_terminal:
            return False
        spec = JobSpec.model_validate_json(job["spec_json"])
        update = self._finalize(job, spec)
        if not self.store.update_job(job_id, if_state=job["state"], **update):
            return False
        self.audit.record(
            "finished", self._audit_view(job, spec), state=update["state"], exit_code=update.get("exit_code")
        )
        return True

    def _finalize(self, job: Dict, spec: JobSpec) -> Dict:
        now = self.clock()
        try:
            self.provider.fetch_outputs(
                job["external_job_id"], self.staging.path(job["staging_id"]), [b.channel for b in spec.outputs]
            )
        except (ProviderError, OSError) as error:
            return {
                "state": JobState.FAILED.value,
                "failure_reason": FailureReason.STAGING_FAILED.value,
                "provider_detail": f"fetching the outputs failed: {error}"[:1000],
                "exit_code": 0,
                "finished_at": now,
            }
        try:
            outputs = [self.staging.archive_output(job["staging_id"], b.channel) for b in spec.outputs]
        except FileNotFoundError as error:
            return {
                "state": JobState.FAILED.value,
                "failure_reason": FailureReason.OUTPUT_MISSING.value,
                "provider_detail": str(error),
                "exit_code": 0,
                "finished_at": now,
            }
        except (UnsafeArchive, OSError) as error:
            return {
                "state": JobState.FAILED.value,
                "failure_reason": FailureReason.STAGING_FAILED.value,
                "provider_detail": f"archiving the outputs failed: {error}"[:1000],
                "exit_code": 0,
                "finished_at": now,
            }
        started_at = job["started_at"] or now
        manifest = Manifest(
            job_id=job["job_id"],
            state=JobState.SUCCEEDED,
            exit_code=0,
            backend_id=self.config.backend_id,
            external_job_id=job["external_job_id"],
            image=spec.runtime.image,
            profile=spec.profile,
            outputs=outputs,
            timing={"queued_s": round(started_at - job["submitted_at"], 3), "running_s": round(now - started_at, 3)},
        )
        return {
            "state": JobState.SUCCEEDED.value,
            "exit_code": 0,
            "finished_at": now,
            "manifest_json": manifest.model_dump_json(),
        }

    def logs(self, job_id: str, cursor: Optional[str], max_bytes: int) -> LogChunk:
        """
        Return the job's log from the gateway's copy, which the regular check of all jobs extends.
        """
        job = self._job_or_404(job_id)
        try:
            offset = parse_offset(cursor)
        except InvalidCursor as error:
            raise GatewayError(400, ErrorCode.VALIDATION_FAILED, str(error)) from error
        max_bytes = max(1, min(max_bytes, self.config.limits.max_log_bytes))
        path = self._log_path(job_id)
        raw = b""
        if path.exists():
            with path.open("rb") as log:
                log.seek(offset)
                raw = log.read(max_bytes + 3)
        end = chunk_end(raw, 0, max_bytes)
        complete = JobState(job["state"]).is_terminal and (job["log_complete"] or not job["external_job_id"])
        return LogChunk(
            data=raw[:end].decode("utf-8", errors="replace"),
            next_cursor=str(offset + end),
            eof=bool(complete) and end == len(raw),
        )

    def cancel(self, job_id: str) -> JobStatus:
        job = self._job_or_404(job_id)
        if not JobState(job["state"]).is_terminal:
            self._cancel(job, "canceled")
        return self.status(job_id)

    def _cancel(self, job: Dict, event: str, detail: Optional[str] = None) -> None:
        if job["external_job_id"]:
            try:
                self.provider.cancel(job["external_job_id"])
            except ProviderError as error:
                detail = f"{detail + '; ' if detail else ''}canceling on the scheduler failed: {error}"[:1000]
        update = {"state": JobState.CANCELED.value, "finished_at": self.clock()}
        if detail:
            update["provider_detail"] = detail
        if self.store.update_job(job["job_id"], if_state=job["state"], **update):
            self.audit.record(event, self._audit_view(job, JobSpec.model_validate_json(job["spec_json"])))

    def expire_leases(self) -> None:
        """
        Cancel every unfinished job whose status nobody asked for within lease_s.

        Kaapana asks for the status of a job until it is finished, so a job nobody asks about is abandoned:
        its Airflow task was marked failed, or the Airflow scheduler is gone. The lease starts when the submission
        ends; jobs without a scheduler job id are left to abandon_interrupted_submissions.
        """
        if self.config.lease_s is None:
            return
        unfinished = [state.value for state in JobState if not state.is_terminal]
        for job in self.store.jobs_in_states(unfinished):
            if not job["external_job_id"]:
                continue
            if self.clock() - (job["last_seen_at"] or job["submitted_at"]) <= self.config.lease_s:
                continue
            try:
                with self._refresh_lock:
                    job = self.store.get_job(job["job_id"])
                    if JobState(job["state"]).is_terminal:
                        continue
                    self._refresh(job)
                    job = self.store.get_job(job["job_id"])
                    if job["job_id"] in self._finalizing:
                        continue
                    if not JobState(job["state"]).is_terminal:
                        detail = f"lease expired: no status request for {self.config.lease_s} s"
                        self._cancel(job, "lease_expired", detail)
            except Exception as error:
                logger.warning(f"Lease of job {job['job_id']} expired, but canceling it failed: {error}")

    def manifest(self, job_id: str) -> Manifest:
        job = self._job_or_404(job_id)
        state = JobState(job["state"])
        if not state.is_terminal:
            raise GatewayError(409, ErrorCode.VALIDATION_FAILED, "the job is not finished")
        if job["manifest_json"]:
            return Manifest.model_validate_json(job["manifest_json"])
        spec = JobSpec.model_validate_json(job["spec_json"])
        return Manifest(
            job_id=job_id,
            state=state,
            exit_code=job["exit_code"],
            failure_reason=job["failure_reason"],
            backend_id=self.config.backend_id,
            external_job_id=job["external_job_id"],
            image=spec.runtime.image,
            profile=spec.profile,
        )

    def output_archive(self, job_id: str, channel: str):
        """
        Return the path and checksum of an output channel's archive of a succeeded job.
        """
        manifest = self.manifest(job_id)
        output = manifest.output(channel) if manifest.state == JobState.SUCCEEDED else None
        path = self.staging.output_archive(self._job_or_404(job_id)["staging_id"], channel)
        if output is None or not path.is_file():
            raise GatewayError(404, ErrorCode.NOT_FOUND, f"job {job_id} has no output {channel}")
        return path, output.sha256
