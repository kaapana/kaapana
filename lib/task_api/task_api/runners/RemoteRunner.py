import math
import os
import ssl
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Union
from urllib.parse import urlsplit

import httpx
import yaml
from kaapana_containers.kubernetes.utils import RESOLVE_IMAGE_TIMEOUT_S, ImageResolutionError, KubernetsUtils
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from remote_compute_contract import (
    CONTENT_SHA256_HEADER,
    IDEMPOTENCY_KEY_HEADER,
    RUN_CONTEXT_ENV_NAMES,
    TAR_CONTENT_TYPE,
    Capabilities,
    ChannelBinding,
    ContainerRuntime,
    EnvVar,
    ErrorResponse,
    JobCreated,
    JobSpec,
    JobState,
    JobStatus,
    KaapanaContext,
    LogChunk,
    Manifest,
    Profile,
    Resources,
    StagingCreated,
    UploadResult,
    check_against_capabilities,
)
from remote_compute_contract.archive import UnsafeArchive, safe_extract, sha256_of_file
from task_api.processing_container import pc_models, task_models
from task_api.processing_container.common import create_task_instance
from task_api.processing_container.resources import calculate_bytes
from task_api.runners.base import BaseRunner
from task_api.runners.ChannelStore import ChannelStore
from task_api.runners.errors import RemoteComputeError, RemoteJobFailed

BACKENDS_FILE_ENV = "KAAPANA_REMOTE_COMPUTE_BACKENDS"
DEFAULT_BACKENDS_FILE = Path("/kaapana/mounted/remote-compute/backends.yaml")
GATEWAY_README = "services/remote-compute/remote-compute-gateway/README.md"
MANIFEST_FILENAME = "remote_manifest.json"
RETRIED_STATUS_CODES = (502, 503, 504)


class RemoteBackend(BaseModel):
    """
    Administrator configuration of one gateway. Never part of a workflow definition.

    The token goes with every request, so url must use https unless allow_insecure_http is set.
    poll_interval_s overrides RemoteRunner.poll_interval_s, how often Airflow asks this gateway.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    url: str
    token_file: Optional[Path] = None
    ca_file: Optional[Path] = None
    allow_insecure_http: bool = False
    poll_interval_s: Optional[float] = Field(None, ge=1)

    @model_validator(mode="after")
    def _https_unless_allowed(self) -> "RemoteBackend":
        scheme = urlsplit(self.url).scheme
        if scheme == "http" and not self.allow_insecure_http:
            raise ValueError(
                f"gateway url {self.url} would send the token unencrypted: use https, "
                "or set allow_insecure_http for a local test gateway"
            )
        if scheme not in ("http", "https"):
            raise ValueError(f"gateway url {self.url} must start with https://")
        return self

    def token(self) -> Optional[str]:
        if self.token_file is None:
            return None
        return self.token_file.read_text().strip()

    def verify(self) -> Union[bool, ssl.SSLContext]:
        if self.ca_file is None:
            return True
        try:
            return ssl.create_default_context(cafile=str(self.ca_file))
        except (OSError, ssl.SSLError) as error:
            raise RemoteComputeError(
                f"cannot load the CA file {self.ca_file} of gateway {self.url}: {error}"
            ) from error


class RemoteTaskRun(task_models.TaskRun):
    """
    TaskRun of a remote job. The id is the job id of the gateway.
    """

    backend_id: str
    staging_id: str
    external_job_id: Optional[str] = None
    log_cursor: Optional[str] = None


class RemoteRunner(BaseRunner):
    """
    Runs a task on an external compute backend through a remote-compute gateway.

    The administrator configures the gateway of each backend_id in a backends file: the Secret
    remote-compute-backends, mounted at /kaapana/mounted/remote-compute/backends.yaml, or the file named by
    KAAPANA_REMOTE_COMPUTE_BACKENDS.

    run() takes more than BaseRunner.run(task): the Kaapana context, a ChannelStore and an idempotency key, so the
    Task API CLI can't start this runner; the KaapanaTaskOperator does. The outputs are fetched with fetch_outputs()
    and the staging area deleted with cleanup(), once the run has ended.
    """

    poll_interval_s: float = 5.0
    unreachable_grace_s: float = 900
    running_grace_s: int = 600
    open_walltime_s: int = 86400
    submit_attempts: int = 3
    log_chunk_bytes: int = 256 * 1024
    max_output_bytes: int = 10 * 1024**3
    transport: Optional[httpx.BaseTransport] = None
    backends_file: Optional[Path] = None

    @classmethod
    def backends_path(cls) -> Path:
        return cls.backends_file or Path(os.getenv(BACKENDS_FILE_ENV, DEFAULT_BACKENDS_FILE))

    @classmethod
    def load_backends(cls) -> Dict[str, RemoteBackend]:
        path = cls.backends_path()
        if not path.is_file():
            return {}
        content = yaml.safe_load(path.read_text()) or {}
        try:
            return {name: RemoteBackend(**entry) for name, entry in content.get("backends", {}).items()}
        except ValidationError as error:
            raise RemoteComputeError(f"invalid remote-compute backends file {path}: {error}") from error

    @classmethod
    def backend(cls, backend_id: str) -> RemoteBackend:
        backends = cls.load_backends()
        if backend_id not in backends:
            raise RemoteComputeError(
                f"no remote compute backend {backend_id!r} configured in {cls.backends_path()}; see {GATEWAY_README}"
            )
        return backends[backend_id]

    @classmethod
    @contextmanager
    def _client(cls, backend_id: str, timeout_s: float) -> Iterator[httpx.Client]:
        backend = cls.backend(backend_id)
        headers = {}
        token = backend.token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with httpx.Client(
            base_url=backend.url, headers=headers, timeout=timeout_s, verify=backend.verify(), transport=cls.transport
        ) as client:
            try:
                yield client
            except httpx.TransportError as error:
                raise RemoteComputeError(f"gateway of backend {backend_id!r} unreachable: {error}") from error

    @staticmethod
    def _raise_for_error(response: httpx.Response) -> None:
        if response.is_success:
            return
        try:
            error = ErrorResponse.model_validate_json(response.read()).error
        except (ValidationError, ValueError):
            raise RemoteComputeError(
                f"gateway returned HTTP {response.status_code} for {response.request.method} {response.request.url}",
                status_code=response.status_code,
            ) from None
        raise RemoteComputeError(
            f"gateway error {error.code.value}: {error.message}",
            status_code=response.status_code,
            code=error.code.value,
        )

    @staticmethod
    def _remote_config(task_like) -> task_models.RemoteExecutionConfig:
        if not isinstance(task_like.config, task_models.RemoteExecutionConfig):
            raise ValueError(f"RemoteRunner needs a RemoteExecutionConfig, got {type(task_like.config).__name__}")
        return task_like.config

    @classmethod
    def max_duration_s(cls, config: task_models.RemoteExecutionConfig) -> float:
        """
        Return the longest time that resolving the image, run(), logs() and fetch_outputs() of a job with config can
        take together, each wait counted once. A walltime the workflow leaves open counts as open_walltime_s.
        """
        timeouts = config.timeouts
        return (
            RESOLVE_IMAGE_TIMEOUT_S
            + 2 * timeouts.request_s
            + (cls.submit_attempts + 2) * timeouts.staging_s
            + timeouts.queue_s
            + (config.resources.walltime_s or cls.open_walltime_s)
            + cls.running_grace_s
            + 2 * cls.unreachable_grace_s
        )

    @staticmethod
    def run_context_env(env: List[pc_models.BaseEnv], context: KaapanaContext, image: str) -> List[pc_models.BaseEnv]:
        """
        Return env with the run context of the job, replacing any value the workflow set for it.
        """
        values = {
            "KAAPANA_WORKFLOW_RUN_ID": context.workflow_run_id,
            "KAAPANA_DAG_ID": context.dag_id,
            "KAAPANA_TASK_ID": context.task_id,
            "KAAPANA_IMAGE": image,
        }
        kept = [e for e in env if e.name not in RUN_CONTEXT_ENV_NAMES]
        return kept + [pc_models.BaseEnv(name=name, value=value) for name, value in values.items()]

    @staticmethod
    def allowed_env(task_instance: task_models.TaskInstance, declared_names: Set[str]) -> List[EnvVar]:
        """
        Return the environment sent to the remote job.

        Only variables declared in the task template and the run context leave Kaapana,
        so nothing from KAAPANA_ENVIRONMENT (secrets, in-cluster URLs) can reach the cluster.
        """
        allowed = set(declared_names) | set(RUN_CONTEXT_ENV_NAMES)
        return [EnvVar(name=env.name, value=env.value) for env in task_instance.env if env.name in allowed]

    @classmethod
    def template_resources(cls, declared: Optional[pc_models.Resources]) -> Dict[str, int]:
        """
        Return the memory (MiB) and CPUs that a task template declares for Kubernetes, the limit before the request.
        Values that can't be read are left out.
        """
        found: Dict[str, int] = {}
        if declared is None:
            return found
        for key, field, per_unit in (("memory", "memory_mib", 1024**2), ("cpu", "cpus", 1)):
            value = (declared.limits or {}).get(key) or (declared.requests or {}).get(key)
            if value is None:
                continue
            try:
                found[field] = max(1, math.ceil(calculate_bytes(str(value)) / per_unit))
            except ValueError as error:
                cls._logger.warning(f"Ignoring the template's {key}: {error}")
        return found

    @classmethod
    def resolve_resources(cls, task_instance: task_models.TaskInstance, profile: Optional[Profile] = None) -> Resources:
        """
        Return the resources of the job: what the workflow sets, else the template's memory and CPUs,
        else the profile's default, else the defaults of Resources.
        """
        config = cls._remote_config(task_instance)
        values = (profile.default if profile is not None and profile.default is not None else Resources()).model_dump()
        values.update(cls.template_resources(task_instance.resources))
        values.update(config.resources.model_dump(exclude_none=True))
        return Resources(**values)

    @classmethod
    def build_job_spec(
        cls,
        task_instance: task_models.TaskInstance,
        declared_env_names: Set[str],
        context: KaapanaContext,
        staging_id: str,
        resources: Resources,
        workdir: Optional[str] = None,
    ) -> JobSpec:
        config = cls._remote_config(task_instance)
        return JobSpec(
            kaapana=context,
            backend_id=config.backend_id,
            profile=config.profile,
            resources=resources,
            runtime=ContainerRuntime(image=task_instance.image, workdir=workdir),
            command=task_instance.command,
            env=cls.allowed_env(task_instance, declared_env_names),
            staging_id=staging_id,
            inputs=[ChannelBinding(channel=c.name, mounted_path=c.mounted_path) for c in task_instance.inputs or []],
            outputs=[ChannelBinding(channel=c.name, mounted_path=c.mounted_path) for c in task_instance.outputs or []],
        )

    @classmethod
    def run(
        cls,
        task: task_models.Task,
        context: KaapanaContext,
        channels: ChannelStore,
        idempotency_key: str,
        namespace: Optional[str] = None,
        workdir: Optional[str] = None,
        scratch_dir: Optional[Path] = None,
    ) -> RemoteTaskRun:
        """
        Stage the input channels on the gateway and submit the task as a remote job.

        Returns as soon as the gateway accepted the job; use logs() and fetch_outputs() to follow it and
        cleanup() to delete its staging area.

        The submission is sent up to submit_attempts times with the same idempotency key while the gateway
        can't be reached or answers 502, 503 or 504, so a job it accepted without confirming is not started twice.
        The staging area is deleted if an upload fails or the gateway rejects the job; after any other error the
        job may exist, and the gateway cancels it and deletes its staging area once nobody asks for its status.

        Args:
            task (task_models.Task):
                The task definition with a resolved TaskTemplate, an image pinned by digest
                and a RemoteExecutionConfig.
            context (KaapanaContext):
                Audit information sent to the gateway.
            channels (ChannelStore):
                Access to the data of the input channels.
            idempotency_key (str):
                Submitting again with the same key returns the original job instead of starting a new one.
                Give each new attempt, e.g. an Airflow retry, its own key.
            namespace (str, optional):
                Pin the task's image by digest with KubernetsUtils.resolve_image() in this namespace first, which also finds the
                image's working directory. Without it, the image must already be pinned.
            workdir (str, optional):
                The image's working directory, if the image is already pinned. Runtimes that ignore the image's
                WORKDIR, like Apptainer, start the command there.
            scratch_dir (Path, optional):
                Directory for the archives of the input channels. Defaults to the system's temporary directory.

        Returns:
            RemoteTaskRun:
                A task run whose id is the gateway's job id. The run context (run, DAG, task and image) is added
                to the job's environment.

        Raises:
            ValueError:
                If the task has no RemoteExecutionConfig or no resolved TaskTemplate.
            pydantic.ValidationError:
                If the image isn't pinned by digest or an environment variable looks like a secret.
            remote_compute_contract.CapabilityMismatch:
                If the backend can't serve the requested profile, resources or staging mode.
            RemoteComputeError:
                If the backend isn't configured, or the gateway rejects a request or can't be reached.
        """
        config = cls._remote_config(task)
        if namespace is not None:
            try:
                resolved = KubernetsUtils.resolve_image(task.image, namespace)
            except ImageResolutionError as error:
                raise RemoteComputeError(str(error)) from error
            task = task.model_copy(update={"image": resolved.image})
            workdir = resolved.workdir
        task = task.model_copy(update={"env": cls.run_context_env(task.env or [], context, task.image)})
        if not isinstance(task.taskTemplate, pc_models.TaskTemplate):
            raise ValueError(
                "RemoteRunner needs a resolved TaskTemplate; it can't pull images to read processing-container.json"
            )
        template = task.taskTemplate
        task_instance = create_task_instance(task_template=template, task=task)
        declared = {env.name for env in template.env}
        draft = cls.build_job_spec(task_instance, declared, context, "pending", Resources(), workdir)

        with cls._client(config.backend_id, config.timeouts.request_s) as client:
            response = client.get("/v1/capabilities")
            cls._raise_for_error(response)
            capabilities = Capabilities.model_validate(response.json())
            resources = cls.resolve_resources(task_instance, capabilities.profile(config.profile))
            cls._logger.info(
                f"Resources on {config.backend_id}/{config.profile}: {resources.cpus} CPUs, "
                f"{resources.memory_mib} MiB, {resources.walltime_s} s, {resources.gpus} GPUs"
            )
            draft = draft.model_copy(update={"resources": resources})
            check_against_capabilities(draft, capabilities, config.staging_mode)

            response = client.post("/v1/staging")
            cls._raise_for_error(response)
            staging = StagingCreated.model_validate(response.json())
            staging_path = f"/v1/staging/{staging.staging_id}"
            try:
                cls._upload_inputs(
                    client, task_instance, staging.staging_id, capabilities, config, channels, scratch_dir
                )
            except BaseException:
                cls._delete_quietly(client, staging_path, raise_errors=False)
                raise
            spec = draft.model_copy(update={"staging_id": staging.staging_id})
            try:
                created = cls._submit(client, spec, idempotency_key, config.timeouts.staging_s)
            except RemoteComputeError as error:
                if error.status_code is not None and 400 <= error.status_code < 500:
                    cls._delete_quietly(client, staging_path, raise_errors=False)
                raise
            if created.staging_id != staging.staging_id:
                cls._logger.info(f"Job {created.job_id} already existed; discarding staging {staging.staging_id}")
                cls._delete_quietly(client, staging_path, raise_errors=False)

        cls._logger.info(
            f"Submitted remote job {created.job_id} (backend {created.backend_id}, "
            f"external id {created.external_job_id}, state {created.state.value})"
        )
        run_values = task_instance.model_dump()
        run_values["config"] = config.model_copy(
            update={"resources": task_models.RemoteResources(**resources.model_dump())}
        )
        return RemoteTaskRun(
            id=created.job_id,
            mode="remote",
            backend_id=created.backend_id,
            staging_id=created.staging_id,
            external_job_id=created.external_job_id,
            **run_values,
        )

    @classmethod
    def _submit(cls, client: httpx.Client, spec: JobSpec, idempotency_key: str, timeout_s: float) -> JobCreated:
        for attempt in range(1, cls.submit_attempts + 1):
            last = attempt == cls.submit_attempts
            try:
                response = client.post(
                    "/v1/jobs",
                    content=spec.model_dump_json(),
                    headers={"Content-Type": "application/json", IDEMPOTENCY_KEY_HEADER: idempotency_key},
                    timeout=timeout_s,
                )
            except httpx.TransportError as error:
                if last:
                    raise
                cls._logger.warning(f"Submitting the job failed, retrying with the same idempotency key: {error}")
            else:
                if last or response.status_code not in RETRIED_STATUS_CODES:
                    cls._raise_for_error(response)
                    return JobCreated.model_validate(response.json())
                cls._logger.warning(
                    f"Gateway answered HTTP {response.status_code} to the submission, retrying with the same "
                    "idempotency key"
                )
            time.sleep(cls.poll_interval_s)

    @classmethod
    def _upload_inputs(
        cls,
        client: httpx.Client,
        task_instance: task_models.TaskInstance,
        staging_id: str,
        capabilities: Capabilities,
        config: task_models.RemoteExecutionConfig,
        channels: ChannelStore,
        scratch_dir: Optional[Path],
    ) -> None:
        uploaded_bytes = 0
        for channel in task_instance.inputs or []:
            packed = channels.pack(channel, workdir=scratch_dir)
            try:
                uploaded_bytes += packed.size_bytes
                if uploaded_bytes > capabilities.limits.max_input_bytes:
                    raise RemoteComputeError(
                        f"inputs exceed the gateway limit of {capabilities.limits.max_input_bytes} bytes",
                        code="too_large",
                    )
                response = client.put(
                    f"/v1/staging/{staging_id}/inputs/{channel.name}",
                    content=packed.chunks(),
                    headers={"Content-Type": TAR_CONTENT_TYPE, CONTENT_SHA256_HEADER: packed.sha256},
                    timeout=config.timeouts.staging_s,
                )
                cls._raise_for_error(response)
                result = UploadResult.model_validate(response.json())
                if result.sha256 != packed.sha256:
                    raise RemoteComputeError(
                        f"gateway stored input channel {channel.name!r} with a different checksum",
                        code="checksum_mismatch",
                    )
            finally:
                packed.cleanup()

    @classmethod
    def status(cls, task_run: RemoteTaskRun) -> JobStatus:
        """
        Return the current state of the remote job without blocking.
        """
        with cls._client(task_run.backend_id, cls._remote_config(task_run).timeouts.request_s) as client:
            return cls._status(client, task_run)

    @classmethod
    def _status(cls, client: httpx.Client, task_run: RemoteTaskRun) -> JobStatus:
        response = client.get(f"/v1/jobs/{task_run.id}")
        cls._raise_for_error(response)
        return JobStatus.model_validate(response.json())

    @classmethod
    def read_logs(cls, task_run: RemoteTaskRun) -> LogChunk:
        """
        Return the next chunk of the job's log and advance task_run.log_cursor.
        """
        with cls._client(task_run.backend_id, cls._remote_config(task_run).timeouts.request_s) as client:
            return cls._read_logs(client, task_run)

    @classmethod
    def _read_logs(cls, client: httpx.Client, task_run: RemoteTaskRun) -> LogChunk:
        params = {"max_bytes": cls.log_chunk_bytes}
        if task_run.log_cursor:
            params["cursor"] = task_run.log_cursor
        response = client.get(f"/v1/jobs/{task_run.id}/logs", params=params)
        cls._raise_for_error(response)
        chunk = LogChunk.model_validate(response.json())
        if chunk.next_cursor:
            task_run.log_cursor = chunk.next_cursor
        return chunk

    @classmethod
    def logs(cls, task_run: RemoteTaskRun, follow: bool, startup_timeout: int, log_timeout: int) -> None:
        """
        Write the job's log to the runner's logger.

        With follow, block until the job is terminal, and log every change of the job's state and of the
        scheduler's state or detail, e.g. why the job still waits. Raises TimeoutError if the job is still queued
        after startup_timeout seconds, still running log_timeout seconds after it started, or if the
        gateway can't be reached or reports UNKNOWN for longer than unreachable_grace_s. Every status
        request renews the job's lease on the gateway. Once the job is terminal, a log that makes no progress for
        unreachable_grace_s is left incomplete with a warning.
        """
        poll_interval_s = cls.backend(task_run.backend_id).poll_interval_s or cls.poll_interval_s
        started = time.monotonic()
        running_since: Optional[float] = None
        troubled_since: Optional[float] = None
        stalled_since: Optional[float] = None
        reported = None
        with cls._client(task_run.backend_id, cls._remote_config(task_run).timeouts.request_s) as client:
            while True:
                try:
                    chunk = cls._read_logs(client, task_run)
                    if chunk.data:
                        cls._logger.info(chunk.data.rstrip("\n"))
                    if not follow:
                        return
                    status = cls._status(client, task_run)
                    state = status.state
                    if (state, status.provider_state, status.provider_detail) != reported:
                        reported = (state, status.provider_state, status.provider_detail)
                        cls._logger.info(cls.describe_status(task_run, status))
                except (httpx.TransportError, RemoteComputeError) as error:
                    if getattr(error, "status_code", None) not in (None, *RETRIED_STATUS_CODES):
                        raise
                    chunk, state = None, JobState.UNKNOWN
                    cls._logger.warning(f"Gateway check of remote job {task_run.id} failed, retrying: {error}")
                now = time.monotonic()
                if state == JobState.UNKNOWN:
                    troubled_since = troubled_since or now
                    if now - troubled_since > cls.unreachable_grace_s:
                        raise TimeoutError(
                            f"remote job {task_run.id} unreachable or UNKNOWN for more than {cls.unreachable_grace_s} s"
                        )
                    time.sleep(poll_interval_s)
                    continue
                troubled_since = None
                if state.is_terminal:
                    if chunk.eof:
                        return
                    if chunk.data:
                        stalled_since = None
                        continue
                    stalled_since = stalled_since or now
                    if now - stalled_since > cls.unreachable_grace_s:
                        cls._logger.warning(
                            f"Log of remote job {task_run.id} is incomplete: no new output for "
                            f"{cls.unreachable_grace_s} s"
                        )
                        return
                    time.sleep(poll_interval_s)
                    continue
                if state == JobState.QUEUED and now - started > startup_timeout:
                    raise TimeoutError(f"remote job {task_run.id} still queued after {startup_timeout} s")
                if state == JobState.RUNNING:
                    running_since = running_since or now
                    if now - running_since > log_timeout:
                        raise TimeoutError(f"remote job {task_run.id} still running after {log_timeout} s")
                if not chunk.data:
                    time.sleep(poll_interval_s)

    @staticmethod
    def describe_status(task_run: RemoteTaskRun, status: JobStatus) -> str:
        scheduler = ", ".join(part for part in (status.provider_state, status.provider_detail) if part)
        external = f" ({status.external_job_id})" if status.external_job_id else ""
        return f"Remote job {task_run.id}{external} on {task_run.backend_id}: {status.state.value}" + (
            f" [{scheduler}]" if scheduler else ""
        )

    @classmethod
    def fetch_outputs(
        cls, task_run: RemoteTaskRun, channels: ChannelStore, scratch_dir: Optional[Path] = None
    ) -> Manifest:
        """
        Download, verify and unpack every output channel of a finished job.

        The manifest is also written next to the output channels, to <channel>/../remote_manifest.json.

        Args:
            task_run (RemoteTaskRun):
                The task run returned by run().
            channels (ChannelStore):
                Access to the data of the output channels.
            scratch_dir (Path, optional):
                Directory for the downloaded archives. Defaults to the system's temporary directory.

        Returns:
            Manifest:
                The job's manifest from the gateway.

        Raises:
            RemoteJobFailed:
                If the job didn't succeed, an output doesn't match the manifest's checksums,
                or an output is larger than max_output_bytes.
        """
        config = cls._remote_config(task_run)
        with cls._client(task_run.backend_id, config.timeouts.request_s) as client:
            response = client.get(f"/v1/jobs/{task_run.id}/manifest")
            cls._raise_for_error(response)
            manifest = Manifest.model_validate(response.json())
            if manifest.state != JobState.SUCCEEDED:
                reason = manifest.failure_reason.value if manifest.failure_reason else "unknown"
                raise RemoteJobFailed(
                    f"remote job {task_run.id} ended {manifest.state.value} ({reason}, exit code {manifest.exit_code})",
                    manifest=manifest,
                )
            for channel in task_run.outputs or []:
                cls._fetch_output(client, task_run, channel, manifest, config, channels, scratch_dir)

        outputs = task_run.outputs or []
        if outputs:
            channels.put_file(outputs[0], MANIFEST_FILENAME, manifest.model_dump_json(indent=2).encode())
        return manifest

    @classmethod
    def _fetch_output(
        cls,
        client: httpx.Client,
        task_run: RemoteTaskRun,
        channel: task_models.IOChannel,
        manifest: Manifest,
        config: task_models.RemoteExecutionConfig,
        channels: ChannelStore,
        scratch_dir: Optional[Path],
    ) -> None:
        expected = manifest.output(channel.name)
        if expected is None:
            raise RemoteJobFailed(f"manifest of job {task_run.id} lists no output {channel.name!r}", manifest=manifest)
        limit = cls.max_output_bytes
        if expected.size_bytes > limit:
            raise RemoteJobFailed(
                f"output {channel.name!r} of job {task_run.id} has {expected.size_bytes} bytes, limit is {limit}",
                manifest=manifest,
            )

        with tempfile.TemporaryDirectory(dir=scratch_dir) as workdir:
            archive = Path(workdir, "output.tar")
            with client.stream(
                "GET", f"/v1/jobs/{task_run.id}/outputs/{channel.name}", timeout=config.timeouts.staging_s
            ) as response:
                cls._raise_for_error(response)
                header_sha = response.headers.get(CONTENT_SHA256_HEADER)
                written = 0
                with open(archive, "wb") as out:
                    for chunk in response.iter_bytes():
                        written += len(chunk)
                        if written > limit:
                            raise RemoteJobFailed(
                                f"output {channel.name!r} of job {task_run.id} exceeds the limit of {limit} bytes",
                                manifest=manifest,
                            )
                        out.write(chunk)

            actual = sha256_of_file(archive)
            if actual != expected.sha256 or (header_sha and header_sha != actual):
                raise RemoteJobFailed(
                    f"output {channel.name!r} of job {task_run.id} failed its checksum", manifest=manifest
                )

            staging_dir = Path(workdir, "unpacked")
            try:
                files = safe_extract(archive, staging_dir, max_bytes=limit)
            except UnsafeArchive as error:
                raise RemoteJobFailed(
                    f"output {channel.name!r} of job {task_run.id}: {error}", manifest=manifest
                ) from error
            cls._verify_files(staging_dir, files, expected, task_run, manifest)
            channels.put(channel, staging_dir)

    @staticmethod
    def _verify_files(directory: Path, files: List[str], expected, task_run: RemoteTaskRun, manifest: Manifest):
        if len(files) != expected.file_count:
            raise RemoteJobFailed(
                f"output {expected.channel!r} of job {task_run.id} has {len(files)} files, manifest says "
                f"{expected.file_count}",
                manifest=manifest,
            )
        listed = {entry.path: entry.sha256 for entry in expected.files}
        if listed and set(listed) != set(files):
            raise RemoteJobFailed(
                f"files of output {expected.channel!r} of job {task_run.id} don't match the manifest",
                manifest=manifest,
            )
        for relative in files:
            if relative in listed and sha256_of_file(directory / relative) != listed[relative]:
                raise RemoteJobFailed(
                    f"file {relative!r} in output {expected.channel!r} of job {task_run.id} failed its checksum",
                    manifest=manifest,
                )

    @classmethod
    def stop(cls, task_run: RemoteTaskRun) -> None:
        """
        Cancel the remote job and delete its staging area. Ignores jobs and staging areas the gateway doesn't know.
        """
        with cls._client(task_run.backend_id, cls._remote_config(task_run).timeouts.request_s) as client:
            cls._delete_quietly(client, f"/v1/jobs/{task_run.id}")
            try:
                cls._delete_quietly(client, f"/v1/staging/{task_run.staging_id}")
            except RemoteComputeError as error:
                if error.status_code != 409:
                    raise
                cls._logger.info(f"Keeping the staging area of remote job {task_run.id}: {error}")

    @classmethod
    def cleanup(cls, task_run: RemoteTaskRun) -> None:
        """
        Delete the job's staging area on the gateway.
        """
        with cls._client(task_run.backend_id, cls._remote_config(task_run).timeouts.request_s) as client:
            cls._delete_quietly(client, f"/v1/staging/{task_run.staging_id}")

    @classmethod
    def _delete_quietly(cls, client: httpx.Client, path: str, raise_errors: bool = True) -> None:
        try:
            response = client.delete(path)
            if response.status_code != 404:
                cls._raise_for_error(response)
        except (httpx.HTTPError, RemoteComputeError) as error:
            if raise_errors:
                raise
            cls._logger.warning(f"DELETE {path} failed: {error}")
