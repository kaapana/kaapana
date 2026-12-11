import io
import logging
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import BinaryIO, Callable, Dict, List, Optional, Sequence, Tuple

from remote_compute_contract import FailureReason, JobSpec, JobState, LogChunk
from remote_compute_contract.archive import UnsafeArchive, open_regular_file, safe_extract

from app.config import LsfConfig
from app.providers.base import ProviderError, ProviderStatus, SchedulerProvider, chunk_end, parse_offset
from app.providers.monitor import ClusterMonitor
from app.providers.ssh import SshTransport

logger = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess]

COMMAND_TIMEOUT_S = 120
JOB_NAME_PATTERN = re.compile(r"^kc-[0-9a-f]{12}$")
EXTERNAL_ID_PATTERN = re.compile(r"^(kc-[0-9a-f]{12})\.([0-9]+)$")
SUBMITTED_PATTERN = re.compile(r"Job <([0-9]+)> is submitted")
LOG_HEADER_PATTERN = re.compile(rb"@@log (kc-[0-9a-f]{12}) ([0-9]+) ([0-9]+)@@\n")
EXIT_LINE_PATTERN = re.compile(r"^exit (kc-[0-9a-f]{12})=(.*)$")
NOT_FOUND_PATTERN = re.compile(r"Job <([0-9]+)> is not found")
NOT_FOUND = "NOT FOUND"
BJOBS_FORMAT = 'jobid stat exit_code exit_reason pend_reason exec_host queue delimiter="|"'
QUEUED_STATES = {"PEND", "PSUSP", "WAIT", "PROV"}
RUNNING_STATES = {"RUN", "USUSP", "SSUSP"}
CANCELED_REASONS = ("TERM_OWNER", "TERM_ADMIN", "TERM_FORCE_OWNER", "TERM_FORCE_ADMIN", "KILLED BY OWNER")
WALLTIME_REASONS = ("TERM_RUNLIMIT", "RUN LIMIT", "RUN TIME LIMIT")
MEMORY_REASONS = ("TERM_MEMLIMIT", "MEMORY LIMIT")
GPU_ENVIRONMENT = (
    '[ -z "${CUDA_VISIBLE_DEVICES+set}" ] || export APPTAINERENV_CUDA_VISIBLE_DEVICES="$CUDA_VISIBLE_DEVICES"\n'
)


def _quote(path) -> str:
    return shlex.quote(str(path))


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes, mode: int) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


def _add_directory(tar: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o700
    tar.addfile(info)


def _add_tree(tar: tarfile.TarFile, source: Path, name: str) -> None:
    _add_directory(tar, name)
    for path in sorted(source.rglob("*")):
        relative = f"{name}/{path.relative_to(source).as_posix()}"
        status = path.lstat()
        if stat.S_ISLNK(status.st_mode):
            raise ProviderError(f"refusing to send symlink {relative}")
        if stat.S_ISDIR(status.st_mode):
            _add_directory(tar, relative)
        elif stat.S_ISREG(status.st_mode):
            try:
                handle = open_regular_file(path, status, relative)
            except UnsafeArchive as error:
                raise ProviderError(str(error)) from error
            with handle:
                info = tarfile.TarInfo(relative)
                info.size = os.fstat(handle.fileno()).st_size
                info.mode = 0o600
                tar.addfile(info, handle)
        else:
            raise ProviderError(f"refusing to send special file {relative}")


class LsfProvider(SchedulerProvider):
    """
    Submits each job with bsub and runs its image with Apptainer on a compute node.

    Every job gets a folder below job_root: env (readable by the user only), job.sh, output.log, exit_code,
    and inputs/<channel>/ and outputs/<channel>/. The folder travels as one tar stream, so the same code works
    on a submission host and over ssh. Environment values never appear on a command line.
    """

    def __init__(
        self,
        config: LsfConfig,
        runner: Runner = subprocess.run,
        ssh: Optional[SshTransport] = None,
        monitor: Optional[ClusterMonitor] = None,
    ):
        self.config = config
        self.runner = runner
        self.ssh = ssh
        self.monitor = monitor

    def _command(self, script: str) -> List[str]:
        if self.config.profile_script:
            script = f". {_quote(self.config.profile_script)} && {script}"
        command = ["sh", "-c", script]
        return self.ssh.wrap(command) if self.ssh else command

    def _run(
        self,
        script: str,
        stdin: Optional[BinaryIO] = None,
        stdout=subprocess.PIPE,
        timeout: int = COMMAND_TIMEOUT_S,
        check: bool = True,
        what: str = "lsf",
    ) -> subprocess.CompletedProcess:
        try:
            result = self.runner(
                self._command(script),
                stdin=stdin if stdin is not None else subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as error:
            raise ProviderError(f"{what} failed: {error}") from error
        if check and result.returncode != 0:
            output = [result.stderr, result.stdout if isinstance(result.stdout, bytes) else b""]
            message = "\n".join(part.decode("utf-8", errors="replace").strip() for part in output if part)
            raise ProviderError(f"{what} failed: {message.strip()[-1000:]}")
        return result

    def _job_dir(self, job_name: str) -> str:
        return f"{self.config.job_root.rstrip('/')}/{job_name}"

    @staticmethod
    def _parse_id(external_id: str) -> Optional[Tuple[str, str]]:
        match = EXTERNAL_ID_PATTERN.match(external_id or "")
        return (match.group(1), match.group(2)) if match else None

    def validate(self, spec: JobSpec) -> None:
        if spec.profile not in self.config.queues:
            raise ProviderError(f"no LSF queue configured for profile {spec.profile}")

    def env_file(self, spec: JobSpec) -> str:
        return "".join(f"{env.name}={shlex.quote(env.value)}\n" for env in spec.env)

    def image_file(self, spec: JobSpec) -> str:
        digest = spec.runtime.image.rsplit("@", 1)[1].replace(":", "-")
        if self.config.apptainer_cache_dir:
            return _quote(f"{self.config.apptainer_cache_dir.rstrip('/')}/sif/{digest}.sif")
        return f'"$HOME/.apptainer/sif/{digest}.sif"'

    def job_script(self, spec: JobSpec, job_dir: str) -> str:
        output = _quote(job_dir + "/output.log")
        squashfs = f"-mem {max(128, spec.resources.memory_mib // 2)}M -processors {spec.resources.cpus}"
        build = [self.config.apptainer_binary, "build", "--mksquashfs-args", squashfs]
        arguments = [self.config.apptainer_binary, "exec" if spec.command else "run", "--containall", "--cleanenv"]
        if spec.resources.gpus:
            arguments.append("--nv")
        if self.config.isolate_network:
            arguments += ["--net", "--network", "none"]
        if self.config.writable_tmpfs:
            arguments.append("--writable-tmpfs")
        arguments += ["--env-file", f"{job_dir}/env"]
        if spec.runtime.workdir:
            arguments += ["--pwd", spec.runtime.workdir]
        for binding in spec.inputs:
            arguments += ["--bind", f"{job_dir}/inputs/{binding.channel}:{binding.mounted_path}:ro"]
        for binding in spec.outputs:
            arguments += ["--bind", f"{job_dir}/outputs/{binding.channel}:{binding.mounted_path}"]
        exit_file = _quote(f"{job_dir}/exit_code")
        gpus = GPU_ENVIRONMENT if spec.resources.gpus else ""
        cache = self.config.apptainer_cache_dir
        cache_line = f"export APPTAINER_CACHEDIR={_quote(cache)}\n" if cache else ""
        return (
            "#!/bin/sh\n"
            f"{cache_line}"
            f"{gpus}"
            f"sif={self.image_file(spec)}\n"
            "rc=0\n"
            'if [ ! -s "$sif" ]; then\n'
            '    mkdir -p "$(dirname "$sif")" && '
            f'{shlex.join(build)} "$sif.$$.tmp" {_quote("docker://" + spec.runtime.image)} > {output} 2>&1 && '
            'mv -f "$sif.$$.tmp" "$sif"\n'
            "    rc=$?\n"
            '    rm -f "$sif.$$.tmp"\n'
            "fi\n"
            'if [ "$rc" = 0 ]; then\n'
            f'    {shlex.join(arguments)} "$sif" {shlex.join(spec.command or [])} >> {output} 2>&1\n'
            "    rc=$?\n"
            "fi\n"
            f"printf '%s\\n' \"$rc\" > {exit_file}.tmp && mv {exit_file}.tmp {exit_file}\n"
            'exit "$rc"\n'
        )

    def bsub_arguments(self, spec: JobSpec, job_dir: str, job_name: str) -> List[str]:
        minutes = max(1, math.ceil(spec.resources.walltime_s / 60))
        memory_gb = max(1, math.ceil(spec.resources.memory_mib / 1024))
        return [
            "bsub",
            "-q",
            self.config.queues[spec.profile],
            "-J",
            job_name,
            "-n",
            str(spec.resources.cpus),
            "-W",
            str(minutes),
            "-R",
            f"rusage[mem={memory_gb}G] span[hosts=1]",
            *(["-gpu", f"num={spec.resources.gpus}"] if spec.resources.gpus else []),
            "-o",
            f"{job_dir}/lsf.out",
            "sh",
            f"{job_dir}/job.sh",
        ]

    def _bundle(self, handle: BinaryIO, spec: JobSpec, workdir: Optional[Path], job_dir: str) -> None:
        with tarfile.open(fileobj=handle, mode="w", format=tarfile.PAX_FORMAT) as tar:
            _add_bytes(tar, "env", self.env_file(spec).encode("utf-8"), 0o600)
            _add_bytes(tar, "job.sh", self.job_script(spec, job_dir).encode("utf-8"), 0o700)
            _add_directory(tar, "inputs")
            _add_directory(tar, "outputs")
            for binding in spec.inputs:
                _add_tree(tar, Path(workdir) / "inputs" / binding.channel, f"inputs/{binding.channel}")
            for binding in spec.outputs:
                _add_directory(tar, f"outputs/{binding.channel}")

    def submit(self, spec: JobSpec, workdir: Path, job_name: str) -> str:
        if not JOB_NAME_PATTERN.match(job_name):
            raise ProviderError(f"unexpected job name {job_name!r}")
        job_dir = self._job_dir(job_name)
        with tempfile.TemporaryFile() as bundle:
            self._bundle(bundle, spec, workdir, job_dir)
            bundle.seek(0)
            folder = _quote(job_dir)
            script = (
                f"umask 077 && mkdir -p {folder} && tar -xf - -C {folder} && "
                f"{{ {shlex.join(self.bsub_arguments(spec, job_dir, job_name))} "
                f"|| {{ rc=$?; rm -rf -- {folder}; exit $rc; }}; }}"
            )
            result = self._run(script, stdin=bundle, timeout=self.config.transfer_timeout_s, what="bsub")
        output = result.stdout.decode("utf-8", errors="replace")
        match = SUBMITTED_PATTERN.search(output)
        if not match:
            raise ProviderError(f"bsub returned no job id: {output.strip()[-500:]}")
        return f"{job_name}.{match.group(1)}"

    def status(self, external_id: str) -> ProviderStatus:
        return self.statuses([external_id])[external_id]

    def statuses(self, external_ids: Sequence[str]) -> Dict[str, ProviderStatus]:
        result, jobs = {}, {}
        for external_id in external_ids:
            parsed = self._parse_id(external_id)
            if parsed is None:
                result[external_id] = ProviderStatus(state=JobState.UNKNOWN, detail="not an lsf job id")
            else:
                jobs[external_id] = parsed
        if self.monitor and jobs:
            try:
                known = self.monitor.statuses(lsf_id for _, lsf_id in jobs.values())
            except Exception:
                logger.exception("Reading the job states from the cluster monitor failed, asking LSF instead")
                known = {}
            for external_id, (_, lsf_id) in list(jobs.items()):
                if lsf_id in known:
                    result[external_id] = known[lsf_id]
                    del jobs[external_id]
        if not jobs:
            return result
        exit_files = "; ".join(
            f"printf 'exit {name}=%s\\n' \"$(cat {_quote(self._job_dir(name) + '/exit_code')} 2>/dev/null)\""
            for name, _ in jobs.values()
        )
        lsf_ids = " ".join(lsf_id for _, lsf_id in jobs.values())
        script = f"{exit_files}; bjobs -noheader -o {_quote(BJOBS_FORMAT)} {lsf_ids} 2>&1 | sed 's/^/bjobs=/'"
        try:
            output = self._run(script, what="bjobs").stdout.decode("utf-8", errors="replace")
        except ProviderError as error:
            unknown = ProviderStatus(state=JobState.UNKNOWN, detail=str(error)[:500])
            return {**result, **{external_id: unknown for external_id in jobs}}
        exit_values, bjobs = self.parse_statuses(output)
        for external_id, (name, lsf_id) in jobs.items():
            result[external_id] = self.job_status(exit_values.get(name, ""), bjobs.get(lsf_id))
        return result

    @staticmethod
    def parse_statuses(output: str) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
        """
        Split the output of the status script into the exit_code file of each job name and the bjobs fields
        after the job id of each LSF job id. A job LSF doesn't know gets the single field NOT_FOUND.
        """
        exit_values, bjobs = {}, {}
        for line in output.splitlines():
            match = EXIT_LINE_PATTERN.match(line)
            not_found = NOT_FOUND_PATTERN.search(line) if line.startswith("bjobs=") else None
            if match:
                exit_values.setdefault(match.group(1), match.group(2).strip())
            elif not_found:
                bjobs.setdefault(not_found.group(1), [NOT_FOUND])
            elif line.startswith("bjobs=") and "|" in line:
                fields = [field.strip() for field in line[len("bjobs=") :].split("|")]
                bjobs.setdefault(fields[0], fields[1:])
        return exit_values, bjobs

    @staticmethod
    def job_status(exit_value: str, fields: Optional[List[str]]) -> ProviderStatus:
        stat, lsf_exit, reason, pending, host, queue = ((fields or []) + [""] * 6)[:6]
        stat = stat.upper()
        lsf_exit = int(lsf_exit) if lsf_exit.isdigit() else None
        reason_upper = reason.upper()
        detail = reason if reason and reason != "-" else None

        if stat == "EXIT":
            if any(r in reason_upper for r in CANCELED_REASONS):
                return ProviderStatus(state=JobState.CANCELED, exit_code=lsf_exit, provider_state=stat, detail=detail)
            if any(r in reason_upper for r in WALLTIME_REASONS):
                return ProviderStatus(
                    state=JobState.FAILED,
                    exit_code=lsf_exit,
                    failure_reason=FailureReason.WALLTIME_EXCEEDED,
                    provider_state=stat,
                    detail=detail,
                )
            if any(r in reason_upper for r in MEMORY_REASONS):
                return ProviderStatus(
                    state=JobState.FAILED,
                    exit_code=lsf_exit,
                    failure_reason=FailureReason.OUT_OF_MEMORY,
                    provider_state=stat,
                    detail=detail,
                )
        if exit_value.isdigit():
            exit_code = int(exit_value)
            if exit_code == 0:
                return ProviderStatus(state=JobState.SUCCEEDED, exit_code=0, provider_state=stat or None)
            return ProviderStatus(
                state=JobState.FAILED,
                exit_code=exit_code,
                failure_reason=FailureReason.NONZERO_EXIT,
                provider_state=stat or None,
            )
        if stat == NOT_FOUND:
            return ProviderStatus(
                state=JobState.FAILED,
                failure_reason=FailureReason.PROVIDER_ERROR,
                provider_state=stat,
                detail="LSF doesn't know the job and it left no exit code",
            )
        if stat in QUEUED_STATES:
            where = f"queue {queue}" if queue and queue != "-" else None
            why = pending.rstrip(";").strip() if pending and pending != "-" else None
            detail = ": ".join(part for part in (where, why) if part) or None
            return ProviderStatus(state=JobState.QUEUED, provider_state=stat, detail=detail)
        if stat in RUNNING_STATES:
            detail = f"on {host}" if host and host != "-" else None
            return ProviderStatus(state=JobState.RUNNING, provider_state=stat, detail=detail)
        if stat == "DONE":
            return ProviderStatus(state=JobState.SUCCEEDED, exit_code=0, provider_state=stat)
        if stat == "EXIT":
            if lsf_exit:
                return ProviderStatus(
                    state=JobState.FAILED,
                    exit_code=lsf_exit,
                    failure_reason=FailureReason.NONZERO_EXIT,
                    provider_state=stat,
                    detail=detail,
                )
            return ProviderStatus(
                state=JobState.FAILED,
                failure_reason=FailureReason.PROVIDER_ERROR,
                provider_state=stat,
                detail=detail or "the job ended before it wrote an exit code",
            )
        return ProviderStatus(
            state=JobState.UNKNOWN, provider_state=stat or None, detail="|".join(fields or [])[:500] or None
        )

    def logs(self, external_id: str, cursor: Optional[str], max_bytes: int, finished: bool = False) -> LogChunk:
        offset = parse_offset(cursor)
        chunk = self.read_logs([(external_id, cursor, finished)], max_bytes).get(external_id)
        return chunk or LogChunk(data="", next_cursor=str(offset), eof=False)

    def read_logs(self, requests: Sequence[Tuple[str, Optional[str], bool]], max_bytes: int) -> Dict[str, LogChunk]:
        result, wanted = {}, []
        for external_id, cursor, finished in requests:
            parsed = self._parse_id(external_id)
            if parsed is None:
                result[external_id] = LogChunk(data="", next_cursor=cursor, eof=True)
            else:
                wanted.append((external_id, parsed[0], parse_offset(cursor), finished))
        if not wanted:
            return result
        limit = max_bytes + 3
        parts = []
        for _, name, offset, _ in wanted:
            log_file = _quote(self._job_dir(name) + "/output.log")
            parts.append(
                f"s=$(stat -c %s {log_file} 2>/dev/null || echo 0); n=$((s - {offset})); "
                f"if [ $n -lt 0 ]; then n=0; fi; if [ $n -gt {limit} ]; then n={limit}; fi; "
                f'printf \'@@log {name} %s %s@@\\n\' "$s" "$n"; '
                f"if [ $n -gt 0 ]; then tail -c +{offset + 1} {log_file} | head -c $n; fi"
            )
        try:
            output = self._run("; ".join(parts), check=False, what="reading the logs").stdout or b""
        except ProviderError:
            return result
        chunks, header = {}, LOG_HEADER_PATTERN.search(output)
        while header is not None:
            length = int(header.group(3))
            raw = output[header.end() : header.end() + length]
            if len(raw) < length:
                break
            chunks[header.group(1).decode("ascii")] = (int(header.group(2)), raw)
            header = LOG_HEADER_PATTERN.match(output, header.end() + length)
        for external_id, name, offset, finished in wanted:
            if name not in chunks:
                continue
            size, raw = chunks[name]
            end = chunk_end(raw, 0, max_bytes)
            next_offset = offset + end
            result[external_id] = LogChunk(
                data=raw[:end].decode("utf-8", errors="replace"),
                next_cursor=str(next_offset),
                eof=finished and next_offset >= size,
            )
        return result

    def fetch_outputs(self, external_id: str, workdir: Path, channels: List[str]) -> None:
        parsed = self._parse_id(external_id)
        if not channels or parsed is None:
            return
        outputs = Path(workdir) / "outputs"
        limit = self.config.max_output_bytes
        script = (
            f"cd {_quote(self._job_dir(parsed[0]) + '/outputs')} && "
            f"tar -cf - -- {' '.join(_quote(channel) for channel in channels)} | head -c {limit + 1}"
        )
        incoming = Path(workdir) / f".fetch-{uuid.uuid4().hex}"
        incoming.mkdir()
        try:
            archive = incoming / "outputs.tar"
            with archive.open("wb") as handle:
                self._run(script, stdout=handle, timeout=self.config.transfer_timeout_s, what="fetching outputs")
            if archive.stat().st_size > limit:
                raise ProviderError(f"the outputs exceed {limit} bytes")
            try:
                safe_extract(archive, incoming / "outputs", max_bytes=limit)
            except (UnsafeArchive, tarfile.TarError) as error:
                raise ProviderError(f"the outputs can't be extracted: {error}") from error
            for channel in channels:
                source = incoming / "outputs" / channel
                target = outputs / channel
                if not source.is_dir():
                    if target.is_dir() and not any(target.iterdir()):
                        target.rmdir()
                    continue
                try:
                    os.replace(source, target)
                except OSError:
                    if not (target.is_dir() and any(target.iterdir())):
                        raise
        finally:
            shutil.rmtree(incoming, ignore_errors=True)

    def cancel(self, external_id: str) -> None:
        parsed = self._parse_id(external_id)
        if parsed is not None:
            self._run(f"bkill {parsed[1]}", check=False, what="bkill")

    def cleanup(self, external_id: str) -> None:
        parsed = self._parse_id(external_id)
        if parsed is not None:
            self._run(f"rm -rf -- {_quote(self._job_dir(parsed[0]))}", what="cleanup")

    def abandon(self, job_name: str) -> None:
        if not JOB_NAME_PATTERN.match(job_name):
            raise ProviderError(f"unexpected job name {job_name!r}")
        folder = _quote(self._job_dir(job_name))
        self._run(f"bkill -J {job_name} 0 >/dev/null 2>&1; rm -rf -- {folder}", what="abandon")

    def healthy(self) -> bool:
        queues = " ".join(_quote(queue) for queue in sorted(set(self.config.queues.values())))
        try:
            return self._run(f"bqueues -noheader {queues} >/dev/null", check=False, what="bqueues").returncode == 0
        except ProviderError:
            return False
