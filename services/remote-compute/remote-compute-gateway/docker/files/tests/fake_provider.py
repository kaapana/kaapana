import hashlib
import itertools
import threading
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple

from app.providers.base import ProviderError, ProviderStatus, SchedulerProvider, parse_offset
from remote_compute_contract import FailureReason, JobSpec, JobState, LogChunk

Program = Callable[[Dict[str, Path], Dict[str, Path], Dict[str, str]], Tuple[int, str]]


def checksum_program(inputs: Dict[str, Path], outputs: Dict[str, Path], env: Dict[str, str]) -> Tuple[int, str]:
    lines = []
    for channel, directory in sorted(inputs.items()):
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {channel}/{path.relative_to(directory)}")
    for directory in outputs.values():
        (directory / "checksums.txt").write_text("\n".join(lines) + "\n")
    return 0, f"hashed {len(lines)} files\n"


class FakeJob:
    def __init__(self, spec: JobSpec, workdir: Path, states: Sequence[JobState]):
        self.spec = spec
        self.workdir = workdir
        self.states = list(states)
        self.index = 0
        self.log = ""
        self.exit_code: Optional[int] = None
        self.failure_reason: Optional[FailureReason] = None
        self.executed = False

    @property
    def state(self) -> JobState:
        return self.states[self.index]


class FakeProvider(SchedulerProvider):
    """
    Scheduler stand-in for tests: every status call advances a job by one scripted state,
    and program runs in-process on the staged channels when the job reaches SUCCEEDED.
    """

    def __init__(
        self,
        states: Sequence[str] = ("QUEUED", "RUNNING", "SUCCEEDED"),
        program: Program = checksum_program,
        failure_reason: FailureReason = FailureReason.NONZERO_EXIT,
        reject_images: Sequence[str] = (),
    ):
        self.states = [JobState(s) for s in states]
        self.program = program
        self.failure_reason = failure_reason
        self.reject_images = tuple(reject_images)
        self.jobs: Dict[str, FakeJob] = {}
        self.canceled = []
        self.cleaned_up = []
        self.abandoned = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def validate(self, spec: JobSpec) -> None:
        if self.reject_images and spec.runtime.image.startswith(self.reject_images):
            raise ProviderError(f"image {spec.runtime.image} is not runnable here")

    def submit(self, spec: JobSpec, workdir: Path, job_name: str) -> str:
        with self._lock:
            external_id = f"fake-{next(self._ids)}"
            self.jobs[external_id] = FakeJob(spec, workdir, self.states)
        return external_id

    def status(self, external_id: str) -> ProviderStatus:
        job = self.jobs.get(external_id)
        if job is None:
            return ProviderStatus(state=JobState.UNKNOWN, detail="unknown job")
        with self._lock:
            if not job.state.is_terminal:
                job.index = min(job.index + 1, len(job.states) - 1)
            if job.state.is_terminal:
                self._execute(job)
        return ProviderStatus(
            state=job.state,
            exit_code=job.exit_code,
            failure_reason=job.failure_reason,
            provider_state=job.state.value.lower(),
        )

    def _execute(self, job: FakeJob) -> None:
        if job.executed:
            return
        job.executed = True
        if job.state == JobState.CANCELED:
            return
        if job.state == JobState.FAILED:
            job.exit_code = 137 if self.failure_reason == FailureReason.OUT_OF_MEMORY else 1
            job.failure_reason = self.failure_reason
            job.log += "job failed\n"
            return
        inputs = {b.channel: job.workdir / "inputs" / b.channel for b in job.spec.inputs}
        outputs = {b.channel: job.workdir / "outputs" / b.channel for b in job.spec.outputs}
        job.exit_code, log = self.program(inputs, outputs, {e.name: e.value for e in job.spec.env})
        job.log += log
        if job.exit_code != 0:
            job.states[job.index] = JobState.FAILED
            job.failure_reason = FailureReason.NONZERO_EXIT

    def logs(self, external_id: str, cursor: Optional[str], max_bytes: int, finished: bool = False) -> LogChunk:
        offset = parse_offset(cursor)
        job = self.jobs.get(external_id)
        if job is None:
            return LogChunk(data="", eof=True)
        data = job.log[offset : offset + max_bytes]
        next_offset = offset + len(data)
        return LogChunk(data=data, next_cursor=str(next_offset), eof=job.executed and next_offset >= len(job.log))

    def cancel(self, external_id: str) -> None:
        job = self.jobs.get(external_id)
        if job is None or job.state.is_terminal:
            return
        with self._lock:
            self.canceled.append(external_id)
            job.states = job.states[: job.index + 1] + [JobState.CANCELED]
            job.index += 1
            job.executed = True

    def cleanup(self, external_id: str) -> None:
        self.cleaned_up.append(external_id)

    def abandon(self, job_name: str) -> None:
        self.abandoned.append(job_name)
