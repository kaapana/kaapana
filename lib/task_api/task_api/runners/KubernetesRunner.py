import json
import base64
import re
import time
from enum import Enum
from kubernetes import client, config
from urllib3.exceptions import HTTPError
from task_api.processing_container import task_models, pc_models
from task_api.processing_container.resources import compute_memory_resources
from task_api.processing_container.common import (
    create_task_instance,
    get_task_template,
)
from task_api.runners.base import BaseRunner

from typing import Optional, Tuple, List


def generate_pod_name(base_name: str) -> str:
    """
    Generate a valid Kubernetes pod name from an arbitrary string.

    Rules enforced:
    - Lowercase only
    - Allowed characters: [a-z0-9-.]
    - Must start and end with alphanumeric
    - Max length: 62 chars -> dcmsend does not work if local hostname is too long
    """

    sanitized_name = base_name.lower()
    sanitized_name = re.sub(r"[^a-z0-9.-]", "-", sanitized_name)
    sanitized_name = re.sub(r"^[^a-z0-9]+", "", sanitized_name)
    sanitized_name = re.sub(r"[^a-z0-9]+$", "", sanitized_name)
    if len(sanitized_name) > 62:
        sanitized_name = sanitized_name[:62]
        # after cutting, re-strip trailing non-alphanumeric
        sanitized_name = re.sub(r"[^a-z0-9]+$", "", sanitized_name)

    return sanitized_name


class PodPhase(str, Enum):
    PENDING = "Pending"
    RUNNING = "Running"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    UNKNOWN = "Unknown"


def get_volume_and_mounts(
    task_instance: task_models.TaskInstance,
) -> Tuple[List[client.V1Volume], List[client.V1VolumeMount]]:
    volumes = []
    volume_mounts = []
    mount_paths = []
    volume_names = set()

    for channel in [*task_instance.inputs, *task_instance.outputs]:
        if channel.mounted_path in mount_paths:
            continue
        mount_paths.append(channel.mounted_path)

        if isinstance(channel.volume_source, task_models.HostPathVolume):
            v1_volume = client.V1Volume(
                name=f"vol-{channel.name}",
                host_path=client.V1HostPathVolumeSource(path=channel.volume_source.host_path),
            )
        elif isinstance(channel.volume_source, client.V1Volume):
            v1_volume = channel.volume_source
        else:
            raise TypeError(f"Unsupported volume source: {type(channel.volume_source)}")

        if v1_volume.name not in volume_names:
            volumes.append(v1_volume)
            volume_names.add(v1_volume.name)
        volume_mounts.append(
            client.V1VolumeMount(name=v1_volume.name, mount_path=channel.mounted_path, sub_path=channel.sub_path)
        )
    return volumes, volume_mounts


def get_container(
    task_instance: task_models.TaskInstance, volume_mounts: List[client.V1VolumeMount]
) -> client.V1Container:
    env_vars = [
        client.V1EnvVar(name=env.name, value=env.value) for env in task_instance.env
    ]
    return client.V1Container(
        name="main",
        image=task_instance.image,
        command=task_instance.command,
        env=env_vars,
        volume_mounts=volume_mounts,
        resources=client.V1ResourceRequirements(
            limits=task_instance.resources.limits,
            requests=task_instance.resources.requests,
        ),
        image_pull_policy=task_instance.config.imagePullPolicy,
    )


class KubernetesRunner(BaseRunner):
    config.load_config()
    api = client.CoreV1Api()

    @classmethod
    def run(cls, task: task_models.Task, dry_run: bool = False):
        """
        Create and execute a Kubernetes Pod for the given task.

        This method translates a task definition into a Kubernetes Pod spec,
        applies resource and configuration settings, and submits it to the
        cluster via the Kubernetes API. The resulting Pod runs the specified
        task container in `Never` restart mode.

        Workflow:
            1. Resolve image pull secrets and task template.
            2. Create a task instance and derive pod/container configuration.
            3. Compute resource requirements, volumes, and environment variables.
            4. Construct the Kubernetes Pod manifest.
            5. Submit the Pod to the cluster namespace.
            6. Return a `TaskRun` object representing the execution.

        Args:
            task (task_models.Task):
                The task definition, including image, configuration,
                volumes, environment variables, and template reference.
            dry_run (bool):
                If True, build the Pod specification without submitting it
                to Kubernetes. Currently unused in this implementation.

        Returns:
            task_models.TaskRun:
                A task run object containing the Pod name as the run ID,
                execution mode, and metadata derived from the task instance.

        Raises:
            kubernetes.client.exceptions.ApiException:
                If creating the Pod in Kubernetes fails.
            ValueError:
                If the task template cannot be resolved.
        """
        cls._logger.info("Running task in Kubernetes...")

        image_pull_secrets = cls.get_image_pull_secrets(task)
        imagePullSecrets = [secret.name for secret in image_pull_secrets]

        if isinstance(task.taskTemplate, pc_models.TaskTemplate):
            task_template = task.taskTemplate
        else:
            task_template = get_task_template(
                image=task.image,
                task_identifier=task.taskTemplate,
                namespace=task.config.namespace,
                registry_secret=imagePullSecrets[0],
                mode="k8s",
            )

        task_instance = create_task_instance(task_template=task_template, task=task)
        pod_name = generate_pod_name(task_instance.name)
        volumes, volume_mounts = get_volume_and_mounts(task_instance)
        volume_names = {volume.name for volume in volumes}
        for volume in task_instance.config.volumes:
            if volume.name in volume_names:
                continue
            volumes.append(volume)
            volume_names.add(volume.name)
        volume_mounts.extend(task_instance.config.volume_mounts)
        task_instance.resources = compute_memory_resources(task_instance)
        task_container = get_container(
            task_instance=task_instance, volume_mounts=volume_mounts
        )
        task_container.env = task_container.env + task_instance.config.env_vars

        pod_spec = client.V1PodSpec(
            restart_policy="Never",
            containers=[task_container],
            volumes=volumes,
            image_pull_secrets=image_pull_secrets,
        )

        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(
                name=pod_name,
                labels=task_instance.config.labels,
                annotations=task_instance.config.annotations,
            ),
            spec=pod_spec,
        )
        task_instance.config.V1Pod = pod

        if dry_run:
            cls._logger.info(f"Pod was not created in Kubernetes because {dry_run=}.")
            return task_models.TaskRun(
                id="dry-run",
                mode="k8s",
                **task_instance.model_dump(),
            )

        # push pod to Kubernetes
        cls._logger.info(
            f"Creating pod '{pod_name}' in namespace '{task_instance.config.namespace}'..."
        )
        pod = cls.api.create_namespaced_pod(
            namespace=task_instance.config.namespace, body=pod
        )
        id = pod.metadata.name
        return task_models.TaskRun(
            id=id,
            mode="k8s",
            **task_instance.model_dump(),
        )

    @classmethod
    def logs(
        cls,
        task_run: task_models.TaskRun,
        follow: bool = True,
        startup_timeout: int = 30,
        log_timeout: int = 3600,
    ):
        """
        Log stdout and stderr of the container corresponding to task_run.

        With follow, return once the pod has ended. If the log connection ends earlier,
        connect again; a few log lines may then be repeated.

        Args:
            task_run: TaskRun object containing pod metadata.
            follow (bool): Whether to stream logs continuously.
            startup_timeout (int): Time in seconds to wait for pod to start running.
            log_timeout (int): Max time in seconds to stream logs before raising TimeoutError.
        """
        cls._logger.debug("Waiting for pod to start running...")

        # Wait until pod is in Running state
        cls.wait_for_task_status(
            task_run=task_run,
            states=[PodPhase.RUNNING, PodPhase.SUCCEEDED, PodPhase.FAILED],
            timeout=startup_timeout,
        )

        deadline = time.monotonic() + log_timeout
        timeout_message = f"Log streaming exceeded timeout of {log_timeout}s"
        last_line_time = None

        cls._logger.debug("Streaming logs from the pod container...")
        try:
            while True:
                connection_broke = False
                logs = cls._read_log(task_run, follow, last_line_time)
                try:
                    for line in logs:
                        now = time.monotonic()
                        if now > deadline:
                            cls._logger.error(
                                f"{timeout_message} for pod {task_run.id}"
                            )
                            raise TimeoutError(timeout_message)

                        # A line without a line break arrives only when the connection
                        # ends, which can be long after it was written.
                        if line.endswith(b"\n"):
                            last_line_time = now
                        cls._log_line(line)
                except HTTPError as e:
                    if not follow:
                        raise
                    connection_broke = True
                    cls._logger.warning(f"Log connection broke: {e}")

                if not follow:
                    return

                # The end of the log is not the end of the container: the kubelet closes
                # every connection after 4 hours (fixed in its HTTP server).
                log_end = time.monotonic()
                try:
                    cls.wait_for_task_status(
                        task_run=task_run,
                        states=[PodPhase.SUCCEEDED, PodPhase.FAILED],
                        timeout=min(30, deadline - log_end),
                    )
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        cls._logger.error(f"{timeout_message} for pod {task_run.id}")
                        raise TimeoutError(timeout_message)
                    cls._logger.info("Log ended before the pod, connecting again...")
                    continue

                # A pod's phase follows the end of its container within a few seconds.
                # After a longer wait the container went on after the connection ended.
                if connection_broke or time.monotonic() - log_end > 5:
                    try:
                        for line in cls._read_log(task_run, False, last_line_time):
                            cls._log_line(line)
                    except (HTTPError, client.ApiException) as e:
                        # The task is done, a missing rest of its log must not fail it.
                        cls._logger.warning(f"Could not read the end of the log: {e}")
                return

        except TimeoutError:
            raise
        except Exception as e:
            cls._logger.error(f"Error while streaming logs: {e}")
            raise e

    @classmethod
    def _read_log(
        cls,
        task_run: task_models.TaskRun,
        follow: bool,
        last_line_time: Optional[float],
    ):
        """
        Open the container's log, from shortly before last_line_time (monotonic) on.
        """
        since_seconds = None
        if last_line_time is not None:
            since_seconds = int(time.monotonic() - last_line_time) + 2
        return cls.api.read_namespaced_pod_log(
            name=task_run.id,
            namespace=task_run.config.namespace,
            container="main",
            follow=follow,
            since_seconds=since_seconds,
            _preload_content=False,
            _return_http_data_only=True,
            pretty=True,
        )

    @classmethod
    def _log_line(cls, line: bytes):
        # A connection can end within a character.
        cls._logger.info(line.decode("utf-8", errors="replace").rstrip())

    @classmethod
    def stop(cls, task_run: task_models.TaskRun):
        cls.api.delete_namespaced_pod(
            name=task_run.id, namespace=task_run.config.namespace
        )

    @classmethod
    def wait_for_task_status(
        cls,
        task_run: task_models.TaskRun,
        states: List[PodPhase] = [
            PodPhase.RUNNING,
            PodPhase.SUCCEEDED,
            PodPhase.FAILED,
        ],
        timeout: int = 5,
    ) -> PodPhase:
        """
        Wait until the Pod for the TaskRun reached one of the PodPhases in states.

        Arguments:
            task_run: TaskRun object that triggered creation of the Pod
            states: List of PodPhases to wait for the Pod to reach
            timeout: Timeout in seconds to wait for the Pod to reach one of the phases in states

        Return:
            PodPhase of the Pod.

        Raise:
            TimeoutError: If Pod did not reach any of the PodPhases in states within timeout seconds.
        """
        # A watch without resourceVersion is only served once the apiserver's watch
        # cache has caught up with the storage revision (k8s >= 1.30). If that cache
        # lags, the request fails with 504 "Too large resource version", and the
        # kubernetes client does not retry a watch that has timeout_seconds set.
        # A GET of the named pod is served from storage and bypasses that cache.
        deadline = time.monotonic() + timeout
        last_phase = None
        while True:
            try:
                phase = cls.api.read_namespaced_pod(
                    name=task_run.id, namespace=task_run.config.namespace
                ).status.phase
            except client.ApiException as e:
                if e.status != 404:
                    raise
                phase = None  # pod not visible yet
            if phase in states:
                cls._logger.debug(f"Pod entered phase: {phase}")
                return phase
            if time.monotonic() >= deadline:
                break
            if phase != last_phase:
                cls._logger.warning(f"Pod in phase: {phase}")
                last_phase = phase
            time.sleep(1)
        raise TimeoutError(
            f"Pod {task_run.id} in namespace {task_run.config.namespace} did not reach one of the states {states} in {timeout} seconds."
        )

    @classmethod
    def create_image_pull_secret(
        cls, task: task_models.Task, secret_name: str
    ) -> client.V1Secret:
        """
        Create a secret derived from registryUrl, registryUsername, registryPassword
        that can be used as ImagePullSecret
        """
        cls._logger.info("Creating image pull secret...")

        reg_config_json = {
            "auths": {
                task.config.registryUrl: {
                    "username": task.config.registryUsername,
                    "password": task.config.registryPassword,
                    "auth": base64.b64encode(
                        f"{task.config.registryUsername}:{task.config.registryPassword}".encode()
                    ).decode(),
                }
            }
        }

        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(name=secret_name),
            type="kubernetes.io/dockerconfigjson",
            data={
                ".dockerconfigjson": base64.b64encode(
                    json.dumps(reg_config_json).encode()
                ).decode()
            },
        )
        try:
            cls.api.create_namespaced_secret(
                namespace=task.config.namespace, body=secret
            )
        except client.ApiException as e:
            if e.status == 409 or e.reason == "Conflict":
                cls._logger.warning(
                    f"Secret {secret_name} already exists in namespace {task.config.namespace}."
                )
        return secret

    @classmethod
    def get_image_pull_secrets(
        cls, task: task_models.Task
    ) -> List[client.V1LocalObjectReference]:
        image_pull_secrets = []
        if (
            task.config.registryUrl
            and task.config.registryUsername
            and task.config.registryPassword
        ):
            secret_name = f"{generate_pod_name(task.name)}-secret"
            cls.create_image_pull_secret(task, secret_name)
            image_pull_secrets.append(client.V1LocalObjectReference(name=secret_name))
        if task.config.imagePullSecrets:
            image_pull_secrets.extend(
                [
                    client.V1LocalObjectReference(name=name)
                    for name in task.config.imagePullSecrets
                ]
            )
        return image_pull_secrets
