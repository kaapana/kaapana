import hashlib
import json
import re
from datetime import datetime
from enum import Enum
from pathlib import PurePosixPath
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

API_VERSION = "0"

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
CONTENT_SHA256_HEADER = "X-Content-SHA256"
TAR_CONTENT_TYPE = "application/x-tar"

CHANNEL_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FORBIDDEN_ENV_NAME_PARTS = ("SECRET", "PASSWORD", "TOKEN")
MAX_ENV_VALUE_BYTES = 32 * 1024
_DOMAIN_COMPONENT = r"(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9-]*[A-Za-z0-9])"
_DOMAIN = rf"{_DOMAIN_COMPONENT}(?:\.{_DOMAIN_COMPONENT})*(?::[0-9]+)?"
_PATH_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE_DIGEST_PATTERN = re.compile(
    rf"^(?:{_DOMAIN}/)?{_PATH_COMPONENT}(?:/{_PATH_COMPONENT})*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
    r"@sha256:[0-9a-f]{64}$"
)
MOUNTED_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9._/-]*$")

RUN_CONTEXT_ENV_NAMES = (
    "KAAPANA_WORKFLOW_RUN_ID",
    "KAAPANA_DAG_ID",
    "KAAPANA_TASK_ID",
    "KAAPANA_IMAGE",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _validate_channel_name(value: str) -> str:
    if not CHANNEL_NAME_PATTERN.fullmatch(value):
        raise ValueError(f"invalid channel name {value!r}: must match {CHANNEL_NAME_PATTERN.pattern}")
    return value


class JobState(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"
    UNKNOWN = "UNKNOWN"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset({JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED})


class FailureReason(str, Enum):
    NONZERO_EXIT = "nonzero_exit"
    OUT_OF_MEMORY = "out_of_memory"
    WALLTIME_EXCEEDED = "walltime_exceeded"
    OUTPUT_MISSING = "output_missing"
    STAGING_FAILED = "staging_failed"
    PROVIDER_ERROR = "provider_error"


class ErrorCode(str, Enum):
    VALIDATION_FAILED = "validation_failed"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    TOO_LARGE = "too_large"
    UNSUPPORTED = "unsupported"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    PROVIDER_UNAVAILABLE = "provider_unavailable"


class ErrorDetail(_Strict):
    code: ErrorCode
    message: str
    details: Dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(_Strict):
    error: ErrorDetail


class KaapanaContext(_Strict):
    """
    Audit information. Never used in scheduler job names or command lines.
    """

    workflow_run_id: str
    dag_id: str
    task_id: str
    project_id: Optional[str] = None


class Resources(_Strict):
    cpus: int = Field(1, ge=1)
    memory_mib: int = Field(2048, ge=1)
    walltime_s: int = Field(3600, ge=1)
    gpus: int = Field(0, ge=0)


class ContainerRuntime(_Strict):
    type: Literal["container"] = "container"
    image: str
    workdir: Optional[str] = None

    @field_validator("image")
    @classmethod
    def _pinned_by_digest(cls, value: str) -> str:
        if not IMAGE_DIGEST_PATTERN.fullmatch(value):
            raise ValueError(f"image {value!r} must be pinned by digest (<name>@sha256:<64 hex>)")
        return value

    @field_validator("workdir")
    @classmethod
    def _absolute_clean_workdir(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or not MOUNTED_PATH_PATTERN.fullmatch(value):
            raise ValueError(f"workdir {value!r} must be an absolute path of letters, digits, '.', '_', '-' and '/'")
        return value


class EnvVar(_Strict):
    name: str
    value: str

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value: str) -> str:
        if not ENV_NAME_PATTERN.fullmatch(value):
            raise ValueError(f"invalid environment variable name {value!r}")
        upper = value.upper()
        if any(part in upper for part in FORBIDDEN_ENV_NAME_PARTS):
            raise ValueError(f"environment variable {value!r} looks like a secret and may not be sent")
        return value

    @field_validator("value")
    @classmethod
    def _bounded_value(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_ENV_VALUE_BYTES:
            raise ValueError(f"environment variable value exceeds {MAX_ENV_VALUE_BYTES} bytes")
        return value


class ChannelBinding(_Strict):
    channel: str
    mounted_path: str

    @field_validator("channel")
    @classmethod
    def _check_channel(cls, value: str) -> str:
        return _validate_channel_name(value)

    @field_validator("mounted_path")
    @classmethod
    def _absolute_clean_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(f"mounted_path {value!r} must be absolute and must not contain '..'")
        if not MOUNTED_PATH_PATTERN.fullmatch(value):
            raise ValueError(f"mounted_path {value!r} may only contain letters, digits, '.', '_', '-' and '/'")
        return value


class JobSpec(_Strict):
    kaapana: KaapanaContext
    backend_id: str
    profile: str
    resources: Resources = Field(default_factory=Resources)
    runtime: ContainerRuntime
    command: Optional[List[str]] = None
    env: List[EnvVar] = Field(default_factory=list)
    staging_id: str
    inputs: List[ChannelBinding] = Field(default_factory=list)
    outputs: List[ChannelBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> "JobSpec":
        env_names = [env.name for env in self.env]
        if len(env_names) != len(set(env_names)):
            raise ValueError("environment variable names must be unique")
        for label, bindings in (("input", self.inputs), ("output", self.outputs)):
            channels = [binding.channel for binding in bindings]
            if len(channels) != len(set(channels)):
                raise ValueError(f"{label} channel names must be unique")
        mounted = [binding.mounted_path for binding in [*self.inputs, *self.outputs]]
        if len(mounted) != len(set(mounted)):
            raise ValueError("mounted paths of input and output channels must be unique")
        return self

    def digest(self) -> str:
        """
        SHA-256 of the canonical JSON form, used to detect idempotency conflicts.

        staging_id is excluded: a client retrying after an ambiguous response stages
        its inputs again under a new id, but it's still the same request.
        """
        canonical = json.dumps(
            self.model_dump(mode="json", exclude={"staging_id"}), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def scheduler_job_name(idempotency_key: str) -> str:
    """
    Return an opaque job name for the scheduler that contains no Kaapana identifiers.
    """
    return "kc-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:12]


class JobCreated(_Strict):
    job_id: str
    state: JobState
    backend_id: str
    external_job_id: Optional[str] = None
    staging_id: str
    created_at: datetime


class JobStatus(_Strict):
    job_id: str
    state: JobState
    backend_id: str
    external_job_id: Optional[str] = None
    submitted_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    failure_reason: Optional[FailureReason] = None
    provider_state: Optional[str] = None
    provider_detail: Optional[str] = None


class LogChunk(_Strict):
    data: str
    next_cursor: Optional[str] = None
    eof: bool = False


class ManifestFile(_Strict):
    path: str
    sha256: str
    size_bytes: int = Field(..., ge=0)


class OutputManifest(_Strict):
    channel: str
    sha256: str
    size_bytes: int = Field(..., ge=0)
    file_count: int = Field(..., ge=0)
    files: List[ManifestFile] = Field(default_factory=list)

    @field_validator("channel")
    @classmethod
    def _check_channel(cls, value: str) -> str:
        return _validate_channel_name(value)


class Manifest(_Strict):
    job_id: str
    state: JobState
    exit_code: Optional[int] = None
    failure_reason: Optional[FailureReason] = None
    backend_id: str
    external_job_id: Optional[str] = None
    image: str
    profile: str
    outputs: List[OutputManifest] = Field(default_factory=list)
    timing: Dict[str, float] = Field(default_factory=dict)

    def output(self, channel: str) -> Optional[OutputManifest]:
        return next((out for out in self.outputs if out.channel == channel), None)


class ProfileLimits(_Strict):
    cpus: int = Field(..., ge=1)
    memory_mib: int = Field(..., ge=1)
    walltime_s: int = Field(..., ge=1)
    gpus: int = Field(0, ge=0)


class Profile(_Strict):
    """
    A set of limits for jobs. default, if given, fills in the resources a workflow leaves open.
    """

    name: str
    max: ProfileLimits
    default: Optional[Resources] = None

    @model_validator(mode="after")
    def _default_within_max(self) -> "Profile":
        if self.default is not None:
            over = [
                f"{field}={getattr(self.default, field)} > {getattr(self.max, field)}"
                for field in ("cpus", "memory_mib", "walltime_s", "gpus")
                if getattr(self.default, field) > getattr(self.max, field)
            ]
            if over:
                raise ValueError(f"default of profile {self.name!r} exceeds its maximum: {', '.join(over)}")
        return self


class CapabilityLimits(_Strict):
    max_input_bytes: int = Field(..., ge=0)
    max_log_bytes: int = Field(..., ge=0)


class Capabilities(_Strict):
    api_version: str = API_VERSION
    backend_id: str
    profiles: List[Profile]
    runtimes: List[Literal["container"]] = Field(default_factory=lambda: ["container"])
    staging_modes: List[Literal["gateway-transfer"]] = Field(default_factory=lambda: ["gateway-transfer"])
    limits: CapabilityLimits
    lease_s: Optional[int] = Field(None, ge=1)

    def profile(self, name: str) -> Optional[Profile]:
        return next((profile for profile in self.profiles if profile.name == name), None)


class StagingCreated(_Strict):
    staging_id: str
    expires_at: Optional[datetime] = None


class UploadResult(_Strict):
    channel: str
    size_bytes: int = Field(..., ge=0)
    sha256: str
    file_count: int = Field(..., ge=0)
