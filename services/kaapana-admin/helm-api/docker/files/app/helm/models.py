from pydantic import BaseModel, ConfigDict


class HelmResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: bool
    # This is the error text of helm. It is empty when the call succeeded.
    message: str
    # This is the YAML of the rendered Kubernetes objects. It is None when the call failed or rendered nothing.
    manifest: str | None = None


class HelmReleaseState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    # Helm reports the status as one word, for example "deployed" or "failed".
    status: str
    # Helm increases the revision with each change to the release.
    revision: int
    # This is the YAML of the Kubernetes objects of the release.
    manifest: str
