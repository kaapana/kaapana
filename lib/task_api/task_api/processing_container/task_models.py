from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from kubernetes import client as k8sclient
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from task_api.processing_container import pc_models


class HostPathVolume(BaseModel):
    host_path: str


class IOVolume(pc_models.IOBase):
    """
    Represents a storage location for input/output data.
    """

    volume_source: Union[k8sclient.V1Volume, HostPathVolume]
    sub_path: Optional[str] = None
    model_config = ConfigDict(arbitrary_types_allowed=True)


class IOChannel(pc_models.IOBase):
    """
    Binds an IOMount in the container to an IOVolume in external storage.
    """

    sub_path: Optional[str] = None
    volume_source: Union[k8sclient.V1Volume, HostPathVolume]
    model_config = ConfigDict(arbitrary_types_allowed=True)
    mounted_path: str
    description: Optional[str] = None


class BaseConfig(BaseModel):
    labels: Optional[Dict] = {}


class DockerConfig(BaseConfig):
    type: Literal["docker"] = "docker"


class K8sConfig(BaseConfig):
    type: Literal["k8s"] = "k8s"
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")
    namespace: Optional[str] = None
    registryUrl: Optional[str] = None
    registryUsername: Optional[str] = None
    registryPassword: Optional[str] = None
    imagePullSecrets: Optional[List[str]] = None
    env_vars: List[k8sclient.V1EnvVar] = Field(default_factory=list)
    volumes: List[k8sclient.V1Volume] = Field(default_factory=list)
    volume_mounts: List[k8sclient.V1VolumeMount] = Field(default_factory=list)
    imagePullPolicy: Optional[str] = "IfNotPresent"
    annotations: dict = {}


class RemoteResources(BaseModel):
    """
    Resources requested from a remote backend, the fields of remote_compute_contract.Resources.
    Defined here so that task_api needs the contract package only for remote execution.
    A field left open is filled in by the runner: memory and CPUs from the task template's resources,
    then the profile's default on the gateway, then 1 CPU, 2048 MiB, 3600 s and no GPU.
    """

    model_config = ConfigDict(extra="forbid")
    cpus: Optional[int] = Field(None, ge=1)
    memory_mib: Optional[int] = Field(None, ge=1)
    walltime_s: Optional[int] = Field(None, ge=1)
    gpus: Optional[int] = Field(None, ge=0)


class RemoteTimeouts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_s: int = Field(120, ge=1, description="Timeout of each request to the gateway that moves no data")
    queue_s: int = Field(86400, ge=1, description="How long the job may wait in the scheduler's queue")
    staging_s: int = Field(
        3600,
        ge=1,
        description="Timeout of each read or write while channel data moves or a job is submitted, not a total",
    )


class RemoteExecutionConfig(BaseModel):
    """
    Run the task on an external compute backend through a remote-compute gateway.
    Contains no gateway URL, credential, queue name or host path: the runner resolves backend_id
    from administrator configuration.
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["remote"] = "remote"
    backend_id: str
    profile: str = "cpu-default"
    resources: RemoteResources = Field(default_factory=RemoteResources)
    timeouts: RemoteTimeouts = Field(default_factory=RemoteTimeouts)
    staging_mode: Literal["gateway-transfer"] = "gateway-transfer"


def strict_remote_config(value: Any) -> Any:
    """
    Build a dict with type "remote" as RemoteExecutionConfig, so that a mistyped field is an error and the dict
    doesn't fall back to the next config type of the union.
    """
    if isinstance(value, dict) and value.get("type") == "remote":
        return RemoteExecutionConfig(**value)
    return value


TaskConfig = Annotated[
    Optional[Union[K8sConfig, DockerConfig, RemoteExecutionConfig, BaseConfig]], BeforeValidator(strict_remote_config)
]


class Task(pc_models.BaseTask):
    """
    Concrete usage of a TaskTemplate within a workflow.
    Captures how input/output data and parameters are bound for a particular execution.
    """

    name: str
    image: str
    api_version: int = 1
    taskTemplate: Union[str, pc_models.TaskTemplate]
    config: TaskConfig = BaseConfig()

    ### Common attributes for Task, TaskTemplate and TaskInstance with different types per model.
    inputs: List[IOVolume] = Field(default_factory=list)
    outputs: List[IOVolume] = Field(default_factory=list)
    env: Optional[List[pc_models.BaseEnv]] = Field(default_factory=list)

    @field_validator("api_version")
    @classmethod
    def validate_api_version(cls, v: int) -> int:
        if v != 1:
            raise ValueError("api_version must be 1")
        return v


class TaskInstance(pc_models.BaseTask):
    """
    A resolved task, created by merging the Task definition with its associated TaskTemplate.
    """

    ### Common attributes for Task, TaskTemplate and TaskInstance with different types per model.
    inputs: Optional[List[IOChannel]] = None
    outputs: Optional[List[IOChannel]] = None
    env: Optional[List[pc_models.TaskTemplateEnv]] = Field(default_factory=list)

    ### From pc_models.TaskTemplate
    identifier: str
    description: str

    ### From Task
    name: str
    image: str
    taskTemplate: Union[str, pc_models.TaskTemplate]
    config: TaskConfig = BaseConfig()


class TaskRun(TaskInstance):
    """
    Execution record of a TaskInstance. Includes runtime metadata to track and identify the actual container or pod running the task.
    """

    id: str
    mode: str
