import hashlib
import io
import itertools
import json
import re
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import httpx
from remote_compute_contract import (
    CONTENT_SHA256_HEADER,
    IDEMPOTENCY_KEY_HEADER,
    Capabilities,
    JobSpec,
    JobState,
    ManifestFile,
)
from remote_compute_contract.archive import safe_extract

TOKEN = "test-token"

Program = Callable[[Dict[str, Path], Dict[str, Path], Dict[str, str]], Tuple[int, str]]


def checksum_program(inputs: Dict[str, Path], outputs: Dict[str, Path], env: Dict[str, str]) -> Tuple[int, str]:
    lines = []
    for channel, directory in sorted(inputs.items()):
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {channel}/{path.relative_to(directory).as_posix()}")
    for directory in outputs.values():
        (directory / "checksums.txt").write_text("\n".join(lines) + "\n")
    return 0, f"hashed {len(lines)} files\n"


def _tar_directory(directory: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in sorted(directory.rglob("*")):
            tar.add(path, arcname=path.relative_to(directory).as_posix(), recursive=False)
    return buffer.getvalue()


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message, "details": {}}})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class FakeJob:
    def __init__(self, job_id: str, spec: JobSpec, states: Sequence[str]):
        self.job_id = job_id
        self.spec = spec
        self.states = [JobState(s) for s in states]
        self.index = 0
        self.log = ""
        self.exit_code: Optional[int] = None
        self.failure_reason: Optional[str] = None
        self.outputs: Dict[str, bytes] = {}
        self.output_files: Dict[str, List[ManifestFile]] = {}
        self.executed = False

    @property
    def state(self) -> JobState:
        return self.states[self.index]


class FakeGateway:
    """
    In-memory remote-compute gateway for tests, served through httpx.MockTransport.
    Jobs advance one state per status request and run program on their inputs when they reach a terminal state.
    """

    def __init__(
        self,
        backend_id: str = "fake",
        states: Sequence[str] = ("QUEUED", "RUNNING", "SUCCEEDED"),
        program: Program = checksum_program,
        max_cpus: int = 8,
        max_input_bytes: int = 10 * 1024**2,
    ):
        self.backend_id = backend_id
        self.states = states
        self.program = program
        self.capabilities = Capabilities(
            backend_id=backend_id,
            profiles=[
                {"name": "cpu-default", "max": {"cpus": max_cpus, "memory_mib": 32768, "walltime_s": 86400, "gpus": 0}}
            ],
            limits={"max_input_bytes": max_input_bytes, "max_log_bytes": 1024**2},
        )
        self.stagings: Dict[str, Dict[str, bytes]] = {}
        self.deleted_stagings: List[str] = []
        self.jobs: Dict[str, FakeJob] = {}
        self.keys: Dict[str, Tuple[str, str]] = {}
        self.submitted: List[JobSpec] = []
        self.canceled: List[str] = []
        self.requests: List[httpx.Request] = []
        self._ids = itertools.count(1)
        self.tamper_output: Optional[Callable[[bytes], bytes]] = None
        self.tamper_manifest: Optional[Callable[[dict], dict]] = None
        self.provider_detail: Optional[str] = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return _error(401, "unauthorized", "missing or wrong token")
        method, path = request.method, request.url.path
        routes = [
            ("GET", r"/v1/capabilities", self._capabilities),
            ("POST", r"/v1/staging", self._create_staging),
            ("PUT", r"/v1/staging/(?P<sid>[^/]+)/inputs/(?P<channel>[^/]+)", self._upload),
            ("DELETE", r"/v1/staging/(?P<sid>[^/]+)", self._delete_staging),
            ("POST", r"/v1/jobs", self._submit),
            ("GET", r"/v1/jobs/(?P<jid>[^/]+)", self._status),
            ("GET", r"/v1/jobs/(?P<jid>[^/]+)/logs", self._logs),
            ("GET", r"/v1/jobs/(?P<jid>[^/]+)/manifest", self._manifest),
            ("GET", r"/v1/jobs/(?P<jid>[^/]+)/outputs/(?P<channel>[^/]+)", self._output),
            ("DELETE", r"/v1/jobs/(?P<jid>[^/]+)", self._cancel),
        ]
        for route_method, pattern, handler in routes:
            match = re.fullmatch(pattern, path)
            if route_method == method and match:
                return handler(request, **match.groupdict())
        return _error(404, "not_found", f"no route {method} {path}")

    def _capabilities(self, request):
        return httpx.Response(200, json=self.capabilities.model_dump(mode="json"))

    def _create_staging(self, request):
        staging_id = f"stg_{next(self._ids)}"
        self.stagings[staging_id] = {}
        return httpx.Response(201, json={"staging_id": staging_id, "expires_at": None})

    def _upload(self, request, sid, channel):
        if sid not in self.stagings:
            return _error(404, "not_found", "unknown staging area")
        body = request.read()
        digest = hashlib.sha256(body).hexdigest()
        if request.headers.get(CONTENT_SHA256_HEADER) != digest:
            return _error(422, "checksum_mismatch", "upload checksum mismatch")
        with tarfile.open(fileobj=io.BytesIO(body)) as tar:
            file_count = sum(1 for m in tar.getmembers() if m.isfile())
        self.stagings[sid][channel] = body
        return httpx.Response(
            200, json={"channel": channel, "size_bytes": len(body), "sha256": digest, "file_count": file_count}
        )

    def _delete_staging(self, request, sid):
        if any(job.spec.staging_id == sid and not job.state.is_terminal for job in self.jobs.values()):
            return _error(409, "validation_failed", "the job using this staging area is still running")
        if self.stagings.pop(sid, None) is None:
            return _error(404, "not_found", "unknown staging area")
        self.deleted_stagings.append(sid)
        return httpx.Response(204)

    def _submit(self, request):
        key = request.headers.get(IDEMPOTENCY_KEY_HEADER)
        if not key:
            return _error(400, "validation_failed", "Idempotency-Key header is required")
        spec = JobSpec.model_validate_json(request.read())
        if key in self.keys:
            job_id, digest = self.keys[key]
            if digest != spec.digest():
                return _error(409, "idempotency_conflict", "same key, different request")
            return httpx.Response(200, json=self._created(self.jobs[job_id]))
        if spec.staging_id not in self.stagings:
            return _error(404, "not_found", "unknown staging area")
        job = FakeJob(f"job_{next(self._ids)}", spec, self.states)
        self.jobs[job.job_id] = job
        self.keys[key] = (job.job_id, spec.digest())
        self.submitted.append(spec)
        return httpx.Response(201, json=self._created(job))

    def _created(self, job: FakeJob) -> dict:
        return {
            "job_id": job.job_id,
            "state": job.states[0].value,
            "backend_id": self.backend_id,
            "external_job_id": f"fake-{job.job_id}",
            "staging_id": job.spec.staging_id,
            "created_at": _now(),
        }

    def _status(self, request, jid):
        job = self.jobs.get(jid)
        if job is None:
            return _error(404, "not_found", "unknown job")
        if not job.state.is_terminal and jid not in self.canceled:
            job.index = min(job.index + 1, len(job.states) - 1)
        if job.state.is_terminal:
            self._execute(job)
        return httpx.Response(
            200,
            json={
                "job_id": jid,
                "state": job.state.value,
                "backend_id": self.backend_id,
                "external_job_id": f"fake-{jid}",
                "exit_code": job.exit_code,
                "failure_reason": job.failure_reason,
                "provider_state": job.state.value.lower(),
                "provider_detail": self.provider_detail,
            },
        )

    def _execute(self, job: FakeJob) -> None:
        if job.executed:
            return
        job.executed = True
        if job.state != JobState.SUCCEEDED:
            job.exit_code = None if job.state == JobState.CANCELED else 1
            job.failure_reason = None if job.state == JobState.CANCELED else "nonzero_exit"
            job.log += "job did not succeed\n"
            return
        with tempfile.TemporaryDirectory() as workdir:
            inputs, outputs = {}, {}
            for binding in job.spec.inputs:
                directory = Path(workdir, "in", binding.channel)
                safe_extract(io.BytesIO(self.stagings[job.spec.staging_id][binding.channel]), directory)
                inputs[binding.channel] = directory
            for binding in job.spec.outputs:
                outputs[binding.channel] = Path(workdir, "out", binding.channel)
                outputs[binding.channel].mkdir(parents=True)
            env = {e.name: e.value for e in job.spec.env}
            job.exit_code, log = self.program(inputs, outputs, env)
            job.log += log
            if job.exit_code != 0:
                job.states[job.index] = JobState.FAILED
                job.failure_reason = "nonzero_exit"
                return
            for channel, directory in outputs.items():
                job.outputs[channel] = _tar_directory(directory)
                job.output_files[channel] = [
                    ManifestFile(
                        path=p.relative_to(directory).as_posix(),
                        sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                        size_bytes=p.stat().st_size,
                    )
                    for p in sorted(directory.rglob("*"))
                    if p.is_file()
                ]

    def _logs(self, request, jid):
        job = self.jobs.get(jid)
        if job is None:
            return _error(404, "not_found", "unknown job")
        offset = int(request.url.params.get("cursor", 0))
        max_bytes = int(request.url.params.get("max_bytes", 1024))
        data = job.log[offset : offset + max_bytes]
        new_offset = offset + len(data)
        eof = job.state.is_terminal and new_offset >= len(job.log)
        return httpx.Response(200, json={"data": data, "next_cursor": str(new_offset), "eof": eof})

    def _manifest(self, request, jid):
        job = self.jobs.get(jid)
        if job is None:
            return _error(404, "not_found", "unknown job")
        if not job.state.is_terminal:
            return _error(409, "validation_failed", "job is not finished")
        manifest = {
            "job_id": jid,
            "state": job.state.value,
            "exit_code": job.exit_code,
            "failure_reason": job.failure_reason,
            "backend_id": self.backend_id,
            "external_job_id": f"fake-{jid}",
            "image": job.spec.runtime.image,
            "profile": job.spec.profile,
            "outputs": [
                {
                    "channel": channel,
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "size_bytes": len(body),
                    "file_count": len(job.output_files[channel]),
                    "files": [f.model_dump() for f in job.output_files[channel]],
                }
                for channel, body in job.outputs.items()
            ],
            "timing": {"queued_s": 1.0, "running_s": 2.0},
        }
        if self.tamper_manifest:
            manifest = self.tamper_manifest(manifest)
        return httpx.Response(200, content=json.dumps(manifest), headers={"Content-Type": "application/json"})

    def _output(self, request, jid, channel):
        job = self.jobs.get(jid)
        if job is None or channel not in job.outputs:
            return _error(404, "not_found", "unknown job or output channel")
        body = job.outputs[channel]
        if self.tamper_output:
            body = self.tamper_output(body)
        digest = hashlib.sha256(body).hexdigest()
        return httpx.Response(200, content=body, headers={CONTENT_SHA256_HEADER: digest})

    def _cancel(self, request, jid):
        job = self.jobs.get(jid)
        if job is None:
            return _error(404, "not_found", "unknown job")
        if job.state.is_terminal:
            return httpx.Response(200, json={"job_id": jid, "state": job.state.value})
        self.canceled.append(jid)
        job.states = job.states[: job.index + 1] + [JobState.CANCELED]
        job.index += 1
        return httpx.Response(202, json={"job_id": jid, "state": "CANCELED"})
