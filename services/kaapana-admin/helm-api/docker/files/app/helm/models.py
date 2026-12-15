from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class HelmResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: bool
    # This is the error text of helm. It is empty when the call succeeded.
    message: str
    # This is the YAML of the rendered Kubernetes objects. It is None when the call failed or rendered nothing.
    manifest: str | None = None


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
