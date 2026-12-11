import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from remote_compute_contract import FailureReason, JobSpec, JobState, LogChunk

from app.providers.base import InvalidCursor, ProviderError, ProviderStatus, SchedulerProvider, chunk_end
from app.providers.ssh import SshTransport

Runner = Callable[..., subprocess.CompletedProcess]
COMMAND_TIMEOUT_S = 120
PIDS_LIMIT = 1024
PARTIAL_ENTRY_BYTES = 16 * 1024
TIMESTAMP_PATTERN = re.compile(
    rb"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})) "
)
CURSOR_PATTERN = re.compile(r"^([0-9]{1,20})(?:@([0-9T:.Z+-]{20,40}))?$")


class DockerProvider(SchedulerProvider):
    """
    Runs each job as a container on the gateway host: the local stand-in for a cluster scheduler
    with a container runtime (e.g. LSF with Apptainer). Every call passes an argument list, never a shell string.
    Containers run as user (default: the gateway's own user and group), so the gateway can read and delete
    everything a job writes. A missing image is pulled before the job starts, within pull_timeout_s.
    Without ssh, environment values go to an env file in the job's workdir instead of the command line.
    """

    def __init__(
        self,
        binary: str = "docker",
        network: str = "none",
        runner: Runner = subprocess.run,
        ssh: Optional[SshTransport] = None,
        user: Optional[str] = None,
        pull_timeout_s: int = 3600,
    ):
        self.binary = binary
        self.network = network
        self.user = user or f"{os.getuid()}:{os.getgid()}"
        self.runner = runner
        self.ssh = ssh
        self.pull_timeout_s = pull_timeout_s

    def _command(self, *args: str) -> List[str]:
        command = [self.binary, *args]
        return self.ssh.wrap(command) if self.ssh else command

    def _docker(self, *args: str, check: bool = True, timeout: int = COMMAND_TIMEOUT_S) -> subprocess.CompletedProcess:
        try:
            result = self.runner(self._command(*args), capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as error:
            raise ProviderError(f"docker {args[0]} failed: {error}") from error
        if check and result.returncode != 0:
            raise ProviderError(f"docker {args[0]} failed: {result.stderr.strip()}")
        return result

    def validate(self, spec: JobSpec) -> None:
        if spec.resources.gpus:
            raise ProviderError("the docker provider doesn't support GPUs")
        if self.ssh and (spec.inputs or spec.outputs):
            raise ProviderError("the docker provider doesn't support channels over ssh yet")
        if not self.ssh and any("\n" in env.value or "\r" in env.value for env in spec.env):
            raise ProviderError("the docker provider can't pass environment values with line breaks")

    def run_arguments(self, spec: JobSpec, workdir: Path, job_name: str) -> List[str]:
        args = [
            "run",
            "--detach",
            "--name",
            job_name,
            "--label",
            "kaapana.remote-compute=job",
            "--network",
            self.network,
            "--user",
            self.user,
            "--cpus",
            str(spec.resources.cpus),
            "--memory",
            f"{spec.resources.memory_mib}m",
            "--pull",
            "never",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            "--pids-limit",
            str(PIDS_LIMIT),
        ]
        for binding in spec.inputs:
            source = workdir / "inputs" / binding.channel
            args += ["--mount", f"type=bind,source={source},target={binding.mounted_path},readonly"]
        for binding in spec.outputs:
            source = workdir / "outputs" / binding.channel
            args += ["--mount", f"type=bind,source={source},target={binding.mounted_path}"]
        if self.ssh:
            for env in spec.env:
                args += ["--env", f"{env.name}={env.value}"]
        elif spec.env:
            args += ["--env-file", str(workdir / "env")]
        if spec.runtime.workdir:
            args += ["--workdir", spec.runtime.workdir]
        if spec.command:
            args += ["--entrypoint", spec.command[0], "--", spec.runtime.image, *spec.command[1:]]
        else:
            args += ["--", spec.runtime.image]
        return args

    def write_env_file(self, spec: JobSpec, workdir: Path) -> None:
        descriptor = os.open(workdir / "env", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{env.name}={env.value}\n" for env in spec.env))

    def pull(self, image: str) -> None:
        if self._docker("image", "inspect", "--format", "{{.Id}}", image, check=False).returncode != 0:
            self._docker("pull", "--quiet", image, timeout=self.pull_timeout_s)

    def submit(self, spec: JobSpec, workdir: Path, job_name: str) -> str:
        for binding in spec.outputs:
            (workdir / "outputs" / binding.channel).chmod(0o777)
        if spec.env and not self.ssh:
            self.write_env_file(spec, workdir)
        self.pull(spec.runtime.image)
        self._docker(*self.run_arguments(spec, workdir, job_name))
        return job_name

    def status(self, external_id: str) -> ProviderStatus:
        result = self._docker("inspect", "--format", "{{json .State}}", external_id, check=False)
        if result.returncode != 0:
            return ProviderStatus(state=JobState.UNKNOWN, detail=result.stderr.strip()[:500])
        state = json.loads(result.stdout)
        docker_status = state.get("Status")
        if docker_status == "created":
            return ProviderStatus(state=JobState.QUEUED, provider_state=docker_status)
        if docker_status in ("running", "restarting", "paused"):
            return ProviderStatus(state=JobState.RUNNING, provider_state=docker_status)
        if docker_status == "exited":
            exit_code = state.get("ExitCode")
            if state.get("OOMKilled"):
                return ProviderStatus(
                    state=JobState.FAILED,
                    exit_code=exit_code,
                    failure_reason=FailureReason.OUT_OF_MEMORY,
                    provider_state=docker_status,
                )
            if exit_code == 0:
                return ProviderStatus(state=JobState.SUCCEEDED, exit_code=0, provider_state=docker_status)
            return ProviderStatus(
                state=JobState.FAILED,
                exit_code=exit_code,
                failure_reason=FailureReason.NONZERO_EXIT,
                provider_state=docker_status,
                detail=state.get("Error") or None,
            )
        return ProviderStatus(
            state=JobState.FAILED,
            failure_reason=FailureReason.PROVIDER_ERROR,
            provider_state=docker_status,
            detail=state.get("Error") or None,
        )

    @staticmethod
    def _parse_cursor(cursor: Optional[str]) -> Tuple[int, Optional[str]]:
        if not cursor:
            return 0, None
        match = CURSOR_PATTERN.match(cursor)
        if match is None:
            raise InvalidCursor(f"invalid log cursor {cursor!r}")
        return int(match.group(1)), match.group(2)

    @staticmethod
    def _entries(raw: bytes) -> List[Tuple[bytes, bytes]]:
        """
        Split docker logs --timestamps output into (timestamp, message). Docker splits longer lines into
        entries of PARTIAL_ENTRY_BYTES without a newline, each with its own timestamp.
        """
        entries, position = [], 0
        while position < len(raw):
            match = TIMESTAMP_PATTERN.match(raw, position)
            stamp, start = (match.group(1), match.end()) if match else (b"", position)
            newline = raw.find(b"\n", start, start + PARTIAL_ENTRY_BYTES)
            if newline >= 0:
                end = newline + 1
            elif TIMESTAMP_PATTERN.match(raw, start + PARTIAL_ENTRY_BYTES):
                end = start + PARTIAL_ENTRY_BYTES
            else:
                newline = raw.find(b"\n", start)
                end = len(raw) if newline < 0 else newline + 1
            entries.append((stamp, raw[start:end]))
            position = end
        return entries

    def logs(self, external_id: str, cursor: Optional[str], max_bytes: int, finished: bool = False) -> LogChunk:
        """
        The cursor is <offset>@<timestamp>: docker logs --since <timestamp> repeats the entries from that
        timestamp on, of which the first offset bytes were already sent. Each read starts at the last entry
        sent, not at the beginning of the log.
        """
        offset, since = self._parse_cursor(cursor)
        arguments = ["logs", "--timestamps", *(["--since", since] if since else []), external_id]
        try:
            result = self.runner(
                self._command(*arguments), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=COMMAND_TIMEOUT_S
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise ProviderError(f"docker logs failed: {error}") from error
        if result.returncode != 0:
            return LogChunk(data="", next_cursor=cursor, eof=False)
        entries = self._entries(result.stdout)
        text = b"".join(message for _, message in entries)
        end = chunk_end(text, min(offset, len(text)), max_bytes)
        data = text[min(offset, len(text)) : end]
        position, first_of_stamp, stamp = 0, 0, since
        for timestamp, message in entries:
            if timestamp and timestamp.decode() != stamp:
                stamp, first_of_stamp = timestamp.decode(), position
            if position + len(message) > end or (position + len(message) == end and end == len(text)):
                break
            position += len(message)
        next_cursor = f"{end - first_of_stamp}@{stamp}" if stamp else str(end)
        return LogChunk(
            data=data.decode("utf-8", errors="replace"),
            next_cursor=next_cursor,
            eof=finished and end >= len(text),
        )

    def cancel(self, external_id: str) -> None:
        self._docker("stop", "--time", "10", external_id, check=False)

    def cleanup(self, external_id: str) -> None:
        result = self._docker("rm", "--force", external_id, check=False)
        if result.returncode != 0 and "no such container" not in result.stderr.lower():
            raise ProviderError(f"docker rm failed: {result.stderr.strip()}")

    def abandon(self, job_name: str) -> None:
        self.cleanup(job_name)

    def healthy(self) -> bool:
        try:
            return self._docker("version", "--format", "{{.Server.Version}}", check=False).returncode == 0
        except ProviderError:
            return False
