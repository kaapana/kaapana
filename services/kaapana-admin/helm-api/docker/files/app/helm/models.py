from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class HelmFailureReason(StrEnum):
    """These are the reasons for which helm refuses a call, as far as the module recognises them."""

    NAME_IN_USE = "name_in_use"
    NOT_DEPLOYED = "not_deployed"
    OPERATION_IN_PROGRESS = "operation_in_progress"
    CLUSTER_UNREACHABLE = "cluster_unreachable"
    NAMESPACE_NOT_FOUND = "namespace_not_found"
    NO_PERMISSION = "no_permission"
    QUOTA_EXCEEDED = "quota_exceeded"
    OBJECT_EXISTS = "object_exists"
    INVALID_VALUES = "invalid_values"
    INVALID_OBJECT = "invalid_object"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"


class HelmResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: bool
    # This is the error text of helm. It is empty when the call succeeded.
    message: str
    # This is the YAML of the rendered Kubernetes objects. It is None when the call failed or rendered nothing.
    manifest: str | None = None
    # This says why helm refused the call. It is None when the call succeeded.
    reason: HelmFailureReason | None = None


class HelmReleaseStatus(StrEnum):
    """These are all statuses that helm reports for a release."""

    UNKNOWN = "unknown"
    DEPLOYED = "deployed"
    UNINSTALLED = "uninstalled"
    SUPERSEDED = "superseded"
    FAILED = "failed"
    UNINSTALLING = "uninstalling"
    PENDING_INSTALL = "pending-install"
    PENDING_UPGRADE = "pending-upgrade"
    PENDING_ROLLBACK = "pending-rollback"


class HelmReleaseState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: HelmReleaseStatus
    # Helm increases the revision with each change to the release.
    revision: int
    # This is the YAML of the Kubernetes objects of the release.
    manifest: str
