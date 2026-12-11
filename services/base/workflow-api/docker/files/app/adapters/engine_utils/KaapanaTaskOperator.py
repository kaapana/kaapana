import hashlib
import os
import pickle
import shutil
import signal
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Type

from airflow.exceptions import AirflowException, AirflowSkipException
from airflow.models import BaseOperator
from airflow.operators.python import get_current_context
from airflow.utils.context import Context
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from pydantic import BaseModel, ConfigDict
from remote_compute_contract import KaapanaContext
from task_api.processing_container import pc_models, task_models
from task_api.processing_container.common import (
    get_task_template,
    merge_env,
)
from task_api.runners.base import BaseRunner
from task_api.runners.ChannelStore import ProjectRuntimeChannelStore
from task_api.runners.errors import RemoteComputeError, RemoteJobFailed
from task_api.runners.KubernetesRunner import KubernetesRunner, PodPhase
from task_api.runners.RemoteRunner import RemoteRunner

AIRFLOW_HOME = Path(os.getenv("AIRFLOW_HOME"), "/kaapana/mounted/workflows")
AIRFLOW_WORKFLOW_DIR = Path(AIRFLOW_HOME, "data")
PROCESSING_WORKFLOW_DIR = Path("/kaapana/mounted/data")
DEFAULT_NAMESPACE = f"{os.environ['PLATFORM_PREFIX']}-project-admin"  # environ will raise KeyError if not set
SERVICES_NAMESPACE = os.getenv("SERVICES_NAMESPACE", "services")
USER_INPUT_KEY = "task_form"
KAAPANA_SKIP_TASK_RUN_RETURN_CODE = 126
DEFAULT_EXECUTION_TIMEOUT = timedelta(minutes=90)
RUN_REMOTE_ENV = "KAAPANA_RUN_REMOTE"


class IOMapping(BaseModel):
    """
    Represents a mapping between the output of one Airflow task and
    the input of another within a Kaapana workflow.

    This model defines how data is passed between tasks in the workflow DAG
    using specific I/O channels. Each mapping connects a given output channel
    of an upstream task to a corresponding input channel of a downstream task.

    Attributes:
        upstream_operator (BaseOperator):
            The upstream Airflow operator whose output is being used.
        upstream_output_channel (str):
            The name of the output channel of the task template used in the upstream operator.
        input_channel (str):
            The name of the input channel of the task template used in the operator.
    """

    upstream_operator: BaseOperator
    upstream_output_channel: str
    input_channel: str
    model_config = ConfigDict(
        arbitrary_types_allowed=True,
    )


KAAPANA_ENVIRONMENT = [
    client.V1EnvVar(name="KAAPANA_SERVICES_NAMESPACE", value="services"),
    client.V1EnvVar(name="KAAPANA_ADMIN_NAMESPACE", value="admin"),
    client.V1EnvVar(name="KAAPANA_LOG_LEVEL", value="DEBUG"),
    client.V1EnvVar(name="KAAPANA_TIMEZONE", value="Europe/Berlin"),
    client.V1EnvVar(
        name="KAAPANA_KEYCLOAK_URL",
        value="http://keycloak-external-service.admin.svc:80",
    ),
    client.V1EnvVar(
        name="KAAPANA_CLIENT_SECRET",
        value_from=client.V1EnvVarSource(
            secret_key_ref=client.V1SecretKeySelector(
                name="oidc-client-secret",
                key="oidc-client-secret",
            )
        ),
    ),
    client.V1EnvVar(name="KAAPANA_CLIENT_ID", value="kaapana"),
    client.V1EnvVar(name="KAAPANA_OPENSEARCH_HOST", value="opensearch-service.services.svc"),
    client.V1EnvVar(name="KAAPANA_OPENSEARCH_PORT", value="9200"),
    client.V1EnvVar(name="KAAPANA_DEFAULT_OPENSEARCH_INDEX", value="project_admin"),
    client.V1EnvVar(
        name="KAAPANA_PROJECT_USER_PASSWORD",
        value_from=client.V1EnvVarSource(
            secret_key_ref=client.V1SecretKeySelector(
                name="project-user-credentials",
                key="project-user-password",
            )
        ),
    ),
    client.V1EnvVar(
        name="KAAPANA_PROJECT_USER_NAME",
        value_from=client.V1EnvVarSource(
            secret_key_ref=client.V1SecretKeySelector(
                name="project-user-credentials",
                key="project-user",
            )
        ),
    ),
    client.V1EnvVar(name="KAAPANA_AII_URL", value="http://aii-service.services.svc:8080"),
    client.V1EnvVar(
        name="KAAPANA_DICOM_WEB_FILTER_URL",
        value="http://dicom-web-filter-service.services.svc:8080",
    ),
    client.V1EnvVar(
        name="KAAPANA_OPENSEARCH_URL",
        value="http://opensearch-service.services.svc:9200",
    ),
    client.V1EnvVar(
        name="KAAPANA_BACKEND_URL",
        value="http://kaapana-backend-service.services.svc:5000",
    ),
    client.V1EnvVar(name="KAAPANA_MINIO_URL", value="http://minio-service.services.svc:9000"),
    client.V1EnvVar(
        name="KAAPANA_NOTIFICATION_URL",
        value="http://notification-service.services.svc:80",
    ),
]


class KaapanaTaskOperator(BaseOperator):
    def __init__(
        self,
        image: str,
        taskTemplate: str,
        env: list = [],
        command: Optional[List] = None,
        resources: Optional[pc_models.Resources] = None,
        registryUrl: Optional[str] = None,
        registryUsername: Optional[str] = None,
        registryPassword: Optional[str] = None,
        iochannel_maps: List[IOMapping] = [],
        startup_timeout_seconds: int = 3600,
        execution_timeout: Optional[timedelta] = None,
        labels: Dict = {},
        annotations: Optional[Dict[str, str]] = None,
        remote_config: Optional[task_models.RemoteExecutionConfig] = None,
        *args,
        **kwargs,
    ):
        """
        An Airflow operator for executing Kaapana tasks within a Kubernetes environment.

        The `KaapanaTaskOperator` handles the full lifecycle of a Kaapana processing
        task: creating the task definition, preparing input/output volumes,
        submitting the task to a to the Kubernetes cluster, and monitoring its execution.
        It strongly utilizes the taskAPI library from Kaapana.

        This operator is typically used as part of a Kaapana workflow DAG, where
        multiple tasks communicate through defined I/O mappings.

        Args:
            image (str):
                The processing-container image used to execute the task.
            taskTemplate (str):
                The identifier of the task template to use in the processing-container.json file.
            env (list, optional):
                A list of environment variable definitions to inject into the container. Overwrites the default values in the task template.
            command (List, optional):
                A list representing the command to execute in the container. Overwrites the default command in the task template.
            resources (pc_models.Resources, optional):
                Resource configuration (e.g., CPU, memory) for the Kubernetes pod.
            registryUrl (str, optional):
                URL of the container registry used to pull the task image.
            registryUsername (str, optional):
                Username for the container registry.
            registryPassword (str, optional):
                Password for the container registry.
            iochannel_maps (List[IOMapping], optional):
                A list of I/O mappings defining data flow between this task and others.
            annotations (Dict[str, str], optional):
                A dictionary of annotations to add to the Kubernetes pod.
            remote_config (task_models.RemoteExecutionConfig, optional):
                Lets the task run on a remote compute backend: backend, profile, resources and timeouts.
                Contains no URL, credential, queue name or host path; the administrator configures the
                backend's gateway. The task runs there when the run form sets KAAPANA_RUN_REMOTE to true for it,
                usually through a bool field in the workflow.json, and as a pod otherwise.
            execution_timeout (timedelta, optional):
                Time limit of the whole task. Defaults to 90 minutes. A run on a remote compute backend
                defaults to the longest time it can take instead: image resolution, staging, the queue and run
                time limits (one day for a run time the workflow leaves open) and the runner's grace periods.
                pre_execute sets it once the run form is known.
        """
        super().__init__(
            retry_delay=timedelta(seconds=10),
            on_failure_callback=KaapanaTaskOperator.on_failure,
            on_retry_callback=KaapanaTaskOperator.on_retry,
            *args,
            **kwargs,
        )
        self.image = image
        self.taskTemplate = taskTemplate
        self.env = env
        self.command = command
        self.resources = resources
        self.registryUrl = registryUrl
        self.registryUsername = registryUsername
        self.registryPassword = registryPassword
        self.iochannel_maps = iochannel_maps
        self.startup_timeout_seconds = startup_timeout_seconds
        self.labels = labels
        self.annotations = annotations or {}
        if remote_config is not None and not isinstance(remote_config, task_models.RemoteExecutionConfig):
            remote_config = task_models.RemoteExecutionConfig(**remote_config)
        self.remote_config = remote_config
        self.execution_timeout_given = execution_timeout is not None
        self.execution_timeout = execution_timeout or DEFAULT_EXECUTION_TIMEOUT

    def pre_execute(self, context: Context) -> None:
        """
        Give a run on a remote compute backend its own time limit. Airflow starts the timer after this hook, so the
        limit follows the run form; a run as a pod keeps the limit set when the DAG was loaded.
        """
        super().pre_execute(context)
        if self.execution_timeout_given or KaapanaTaskOperator.runner_for(context) is KubernetesRunner:
            return
        self.execution_timeout = timedelta(seconds=RemoteRunner.max_duration_s(self.remote_config))
        self.log.info(f"Time limit of this remote run: {self.execution_timeout}")

    def execute(self, context: Context) -> Any:
        dag_run_id = context["dag_run"].run_id
        self.airflow_workflow_dir = AIRFLOW_WORKFLOW_DIR / dag_run_id
        self.task_run_file = KaapanaTaskOperator.task_run_file_path(context)
        self.runner = KaapanaTaskOperator.runner_for(context)
        self.set_namespace(context)
        os.makedirs(self.airflow_workflow_dir, exist_ok=True)

        # Step 3: Create task.pkl
        task = self._create_task(context)

        # Step 4: Trigger task
        if self._is_remote():
            self.task_run = self._submit_remote_task(task, context)
        else:
            self.task_run = self._submit_task(task)
        signal.signal(signal.SIGTERM, self.handle_sigterm)
        self._save_task_run()

        # Step 5: Monitor until complete
        if self._is_remote():
            return self._monitor_remote_task_run()
        result = self._monitor_task_run()
        return result

    def handle_sigterm(self, signum, frame):
        self.on_kill()
        raise AirflowException("Task was killed gracefully.")

    def _save_task_run(self):
        """
        Save the task_run pkl file in the workflow directory
        """
        self.runner.dump(self.task_run, self.task_run_file)

    def _is_remote(self) -> bool:
        return self.runner is not KubernetesRunner

    def _create_task(self, context: Context) -> task_models.Task:
        # Set outputs based on task_template
        # Remove existing output directories on the host
        task_template = get_task_template(
            image=self.image,
            task_identifier=self.taskTemplate,
            mode="k8s",
            namespace=self.namespace,
            registry_secret="registry-secret",
        )
        self.task_template = task_template
        outputs = []
        for channel in task_template.outputs:
            scheduler_path = Path(self.airflow_workflow_dir / self.task_id / channel.name)
            if scheduler_path.exists() and scheduler_path.is_dir():
                shutil.rmtree(scheduler_path)
            scheduler_path.mkdir(parents=True, exist_ok=True)

            outputs.append(
                task_models.IOVolume(
                    name=channel.name,
                    volume_source=self._workflow_data_volume_source(),
                    sub_path=str(Path(context["dag_run"].run_id, self.task_id, channel.name)),
                )
            )
        inputs = []
        for io_map in self.iochannel_maps:
            task_id = io_map.upstream_operator.task_id
            with open(self.airflow_workflow_dir / Path(f"task_run-{task_id}.pkl"), "rb") as f:
                task_run = pickle.load(f)

            for channel in task_run.outputs:
                if channel.name != io_map.upstream_output_channel:
                    continue
                inputs.append(
                    task_models.IOVolume(
                        name=io_map.input_channel,
                        volume_source=channel.volume_source,
                        sub_path=channel.sub_path,
                    )
                )

        task = task_models.Task(
            name=KaapanaTaskOperator.unique_task_identifer(context),
            image=self.image,
            taskTemplate=self.taskTemplate,
            env=self.env,
            command=self.command,
            outputs=outputs,
            inputs=inputs,
            resources=self.resources,
            config=task_models.K8sConfig(
                namespace=self.namespace,
                registryUrl=self.registryUrl,
                registryUsername=self.registryUsername,
                registryPassword=self.registryPassword,
                imagePullSecrets=["registry-secret"],
                env_vars=KAAPANA_ENVIRONMENT,
                labels={
                    "kaapana.ai/type": "processing-container",
                    **self.labels,
                },
                annotations=self.annotations,
                volumes=[client.V1Volume(name="dshm", empty_dir=client.V1EmptyDirVolumeSource(medium="Memory"))],
                volume_mounts=[client.V1VolumeMount(name="dshm", mount_path="/dev/shm")],
            ),
        )

        return self._merge_user_input(context, task)

    def _workflow_data_volume_source(self) -> client.V1Volume:
        return client.V1Volume(
            name="workflow-data",
            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                claim_name="workflow-data-pv-claim",
                read_only=False,
            ),
        )

    def _merge_user_input(self, context: Context, task: task_models.Task) -> task_models.Task:
        conf = context["dag_run"].conf
        user_input = dict(conf.get(USER_INPUT_KEY, {}).get(self.task_id, {}))
        env = merge_env(
            task.env,
            [pc_models.BaseEnv(**env) for env in user_input.pop("env", [])],
        )
        return task_models.Task(**{**task.model_dump(mode="python", exclude=["env"]), **user_input}, env=env)

    def _submit_task(self, task: task_models.Task) -> task_models.TaskRun:
        try:
            return KubernetesRunner.run(task)
        except ApiException as e:
            KubernetesRunner._logger.warning(
                f"Submitting task to k8s API failed: {e.reason} -> Try to delete conflicting pod."
            )
        try:
            KaapanaTaskOperator.stop_task_pod()
            return KubernetesRunner.run(task)
        except ApiException as e:
            KubernetesRunner._logger.error(f"Submitting task to k8s API is still failing: {e.reason}.")
            raise e

    def _remote_channels(self) -> ProjectRuntimeChannelStore:
        return ProjectRuntimeChannelStore(self.namespace)

    def _remote_scratch_dir(self) -> Path:
        scratch_dir = self.airflow_workflow_dir / ".remote-staging"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        return scratch_dir

    def _submit_remote_task(self, task: task_models.Task, context: Context) -> task_models.TaskRun:
        self.runner.set_logger(self.log)
        remote_task = task_models.Task(
            **task.model_dump(mode="python", exclude={"config", "taskTemplate"}),
            taskTemplate=self.task_template,
            config=self.remote_config,
        )
        conf = context["dag_run"].conf or {}
        kaapana_context = KaapanaContext(
            workflow_run_id=context["dag_run"].run_id,
            dag_id=context["dag"].dag_id,
            task_id=self.task_id,
            project_id=(conf.get("project_form") or {}).get("id"),
        )
        return self.runner.run(
            remote_task,
            context=kaapana_context,
            channels=self._remote_channels(),
            idempotency_key=KaapanaTaskOperator.remote_idempotency_key(context),
            namespace=self.namespace,
            scratch_dir=self._remote_scratch_dir(),
        )

    def _monitor_remote_task_run(self):
        try:
            self.runner.logs(
                self.task_run,
                follow=True,
                startup_timeout=self.remote_config.timeouts.queue_s,
                log_timeout=self.task_run.config.resources.walltime_s + self.runner.running_grace_s,
            )
            manifest = self.runner.fetch_outputs(
                self.task_run, channels=self._remote_channels(), scratch_dir=self._remote_scratch_dir()
            )
        except TimeoutError as error:
            raise AirflowException(str(error)) from error
        except RemoteJobFailed as error:
            if error.manifest and error.manifest.exit_code == KAAPANA_SKIP_TASK_RUN_RETURN_CODE:
                raise AirflowSkipException(f"Task {self.task_run.name} was skipped") from error
            raise AirflowException(str(error)) from error
        finally:
            try:
                self.runner.cleanup(self.task_run)
            except RemoteComputeError as error:
                self.log.warning(f"Could not delete the staging area of remote job {self.task_run.id}: {error}")
        self.log.info(
            f"Remote job {manifest.job_id} succeeded on {manifest.backend_id} (external id {manifest.external_job_id})"
        )

    def _monitor_task_run(self):
        try:
            KubernetesRunner.logs(
                self.task_run,
                follow=True,
                startup_timeout=self.startup_timeout_seconds,
                log_timeout=self.execution_timeout.total_seconds(),
            )
        except TimeoutError:
            final_status = KubernetesRunner.wait_for_task_status(
                self.task_run,
                states=[PodPhase.PENDING, PodPhase.RUNNING],
                timeout=5,
            )
            if final_status == PodPhase.RUNNING:
                raise AirflowException(
                    f"Processing container didn't finish in execution timeout: {self.execution_timeout.total_seconds()} seconds. The corresponding pod will be deleted!"
                )
            elif final_status == PodPhase.PENDING:
                raise AirflowException(
                    f"Processing container didn't start within {self.startup_timeout_seconds} seconds. The corresponding pod will be deleted!"
                )
            else:
                raise AirflowException(f"Processing container in unexpected state: {final_status}")

        final_status = KubernetesRunner.wait_for_task_status(
            self.task_run,
            states=[PodPhase.SUCCEEDED, PodPhase.FAILED],
            timeout=30,
        )
        if final_status == PodPhase.FAILED:
            pod = KubernetesRunner.api.read_namespaced_pod(
                name=self.task_run.id, namespace=self.task_run.config.namespace
            )

            container_name = "main"
            if pod.status.container_statuses:
                for cs in pod.status.container_statuses:
                    if cs.name == container_name:
                        state = cs.state
                        if state.terminated:
                            exit_code = state.terminated.exit_code
                            message = state.terminated.message
                            reason = state.terminated.reason
                        else:
                            raise AirflowException(
                                f"Kubernetes status {final_status} but container {container_name} not terminated"
                            )
                        break
            else:
                raise AirflowException(
                    f"Could not read final container status for pod {pod.name} and container {container_name}"
                )
            if reason == "OOMKilled":
                raise AirflowException(
                    f"Container {container_name} for task {self.task_run.name} was terminated due to OutOfMemory (OOMKilled)"
                )
            if exit_code == KAAPANA_SKIP_TASK_RUN_RETURN_CODE:
                raise AirflowSkipException(f"Task {self.task_run.name} was skipped, {reason=}, {message=}")
            elif exit_code != 0:
                raise AirflowException(f"Processing container failed for task {self.task_run.name}!")
        elif final_status == "Succeeded":
            self.log.info("Processing Container finished successfully!")
        else:
            raise AirflowException(f"Processing container in unexpected state: {final_status}")

    def on_kill(self):
        """
        Make sure that the corresponding pod is removed.
        """
        if not hasattr(self, "task_run"):
            self.log.info("No processing pod to delete.")
            return
        self.runner.stop(self.task_run)
        self.log.info(f"Stopped processing-container: {self.task_run.id}")

    def set_namespace(self, context: Context):
        conf = context["dag_run"].conf
        project_form = conf.get("project_form", {})
        self.namespace = project_form.get("kubernetes_namespace", DEFAULT_NAMESPACE)

    @staticmethod
    def stop_task_pod(context: Context = None):
        context = context or get_current_context()
        runner = KubernetesRunner
        try:
            with open(KaapanaTaskOperator.task_run_file_path(context), "rb") as f:
                task_run = pickle.load(f)
            if task_run.mode == "remote":
                runner = RemoteRunner
            runner.stop(task_run=task_run)
            runner._logger.info(f"Stopped processing-container: {task_run.id}")
        except FileNotFoundError:
            runner._logger.info("Task File not found")
        except client.ApiException as e:
            runner._logger.warning(f"Kubernetes API exception: {e}")
        except RemoteComputeError as e:
            runner._logger.warning(f"Could not cancel remote job: {e}")
        finally:
            return None

    @staticmethod
    def on_failure(context: Context):
        KaapanaTaskOperator.stop_task_pod(context)

    @staticmethod
    def on_retry(context: Context):
        KaapanaTaskOperator.stop_task_pod(context)

    @staticmethod
    def runner_for(context: Context) -> Type[BaseRunner]:
        """
        Return the runner of this task instance: RemoteRunner for a task with a remote_config when the run form
        sets KAAPANA_RUN_REMOTE to true for it, else KubernetesRunner.

        :param context: Dictionary set by Airflow. It contains references to related objects to the task instance.
        """
        task = context["task"]
        if getattr(task, "remote_config", None) is None:
            return KubernetesRunner
        conf = context["dag_run"].conf or {}
        user_env = (conf.get(USER_INPUT_KEY) or {}).get(task.task_id, {}).get("env", [])
        values = [env.get("value") for env in user_env if env.get("name") == RUN_REMOTE_ENV]
        if not values or str(values[-1]).lower() != "true":
            return KubernetesRunner
        return RemoteRunner

    @staticmethod
    def task_run_file_path(context: Context):
        """
        Return the path to the file, where the TaskInstance object will be stored.

        :param context: Dictionary set by Airflow. It contains references to related objects to the task instance.
        """
        task_id = context["task"].task_id
        return Path(AIRFLOW_WORKFLOW_DIR, context["run_id"], f"task_run-{task_id}.pkl")

    @staticmethod
    def remote_idempotency_key(context: Context) -> str:
        """
        Key of one attempt of this task instance on a remote backend, the hash of DAG, run, task, map index and
        try number: a retry or a re-created run gets a new key, and RemoteRunner sends the same key again when it
        repeats a submission whose answer was lost.

        :param context: Dictionary set by Airflow. It contains references to related objects to the task instance.
        """
        ti = context["ti"]
        dag_run = context["dag_run"]
        parts = [ti.dag_id, dag_run.run_id, str(dag_run.id), ti.task_id, str(ti.map_index), str(ti.try_number)]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    def unique_task_identifer(context: Context):
        """
        Set a unique identifier for this task instance.

        :param context: Dictionary set by Airflow. It contains references to related objects to the task instance.
        """
        return f"{context['ti'].run_id}-{context['ti'].task_id}"
