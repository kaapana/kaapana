from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel
from remote_compute_contract import FailureReason, JobSpec, JobState, LogChunk


class ProviderStatus(BaseModel):
    state: JobState
    exit_code: Optional[int] = None
    failure_reason: Optional[FailureReason] = None
    provider_state: Optional[str] = None
    detail: Optional[str] = None


class ProviderError(Exception):
    pass


class InvalidCursor(ProviderError):
    pass


def parse_offset(cursor: Optional[str]) -> int:
    """
    Return the byte offset a log cursor of a provider with plain offsets stands for.
    """
    if cursor is None or cursor == "":
        return 0
    if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 20:
        raise InvalidCursor(f"invalid log cursor {cursor!r}")
    return int(cursor)


def chunk_end(raw: bytes, offset: int, max_bytes: int) -> int:
    """
    Return the end of a chunk of at most max_bytes from offset that doesn't split a UTF-8 character.
    """
    end = min(offset + max_bytes, len(raw))
    while offset < end < len(raw) and raw[end] & 0xC0 == 0x80:
        end -= 1
    if end == offset < len(raw):
        end += 1
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end += 1
    return end


class SchedulerProvider(ABC):
    """
    Adapter between the gateway and one local scheduler, e.g. LSF, Slurm or a container runtime.

    Providers only translate: the gateway owns idempotency, persistence, staging, manifests,
    walltime enforcement and the audit log. A new scheduler is added by implementing this class
    and passing the conformance tests in tests/test_conformance.py.
    """

    @abstractmethod
    def validate(self, spec: JobSpec) -> None:
        """
        Raise ProviderError if this scheduler can't run spec.
        """

    @abstractmethod
    def submit(self, spec: JobSpec, workdir: Path, job_name: str) -> str:
        """
        Start the job and return the scheduler's job id.

        workdir contains inputs/<channel>/ (unpacked) and empty outputs/<channel>/ directories;
        the provider binds them to the channels' mounted_path. job_name contains no Kaapana identifiers.
        """

    @abstractmethod
    def status(self, external_id: str) -> ProviderStatus:
        pass

    @abstractmethod
    def logs(self, external_id: str, cursor: Optional[str], max_bytes: int, finished: bool = False) -> LogChunk:
        """
        Return the log from cursor on. finished tells that the job is terminal, so eof is true once the cursor
        reached the end of the log; the gateway knows the state, so reading logs needs no status request.
        """

    def statuses(self, external_ids: Sequence[str]) -> Dict[str, ProviderStatus]:
        """
        Return the status of several jobs. The gateway checks all its unfinished jobs with one call, so a
        scheduler that can answer for many jobs at once should override this with a single request.
        """
        result = {}
        for external_id in external_ids:
            try:
                result[external_id] = self.status(external_id)
            except ProviderError as error:
                result[external_id] = ProviderStatus(state=JobState.UNKNOWN, detail=str(error)[:500])
        return result

    def read_logs(self, requests: Sequence[Tuple[str, Optional[str], bool]], max_bytes: int) -> Dict[str, LogChunk]:
        """
        Return the next log chunk of several jobs, given as (external_id, cursor, finished). Jobs whose log
        can't be read now are left out and read again later. Override like statuses.
        """
        result = {}
        for external_id, cursor, finished in requests:
            try:
                result[external_id] = self.logs(external_id, cursor, max_bytes, finished=finished)
            except ProviderError:
                continue
        return result

    @abstractmethod
    def cancel(self, external_id: str) -> None:
        """
        Stop the job. Must not fail for jobs that already finished or are unknown.
        """

    def fetch_outputs(self, external_id: str, workdir: Path, channels: List[str]) -> None:
        """
        Bring the output channels of a succeeded job into workdir/outputs/<channel>/ before the gateway
        archives them. Providers whose jobs write there directly need nothing.
        """

    def cleanup(self, external_id: str) -> None:
        """
        Remove what the job left on the scheduler's side. Raise ProviderError if it may still be there, so the
        gateway keeps the staging area and tries again later.
        """

    def abandon(self, job_name: str) -> None:
        """
        Stop and remove whatever a submission under job_name may have left, after a submission whose outcome
        is unknown and that therefore has no scheduler job id. Must not fail if nothing is left, and like cleanup
        raises ProviderError if something may still be there.
        """

    def healthy(self) -> bool:
        return True
