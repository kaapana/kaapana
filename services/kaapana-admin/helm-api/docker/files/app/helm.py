from pathlib import Path

from pydantic import BaseModel, ConfigDict


class HelmError(Exception):
    """The function status raises this error when helm cannot read the status of a release."""


class HelmResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ok: bool
    # This is the error text of helm. It is empty when the call succeeded.
    message: str
    # This is the YAML of the rendered Kubernetes objects. It is None when the call failed or rendered nothing.
    manifest: str | None = None


class ReleaseStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    # Helm reports the status as one word, for example "deployed" or "failed".
    status: str
    # Helm increases the revision with each change to the release.
    revision: int
    # This is the YAML of the Kubernetes objects of the release.
    manifest: str


async def install(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    """Install a chart as a new release. It does not wait until the objects of the release are ready."""
    raise NotImplementedError


async def upgrade(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    """Upgrade a release to the given chart and values. The earlier values of the release are not kept."""
    raise NotImplementedError


async def dry_run(release: str, chart: Path, namespace: str, values_file: Path | None = None) -> HelmResult:
    """Check an install against the cluster without creating anything."""
    raise NotImplementedError


async def lint(chart: Path, values_file: Path | None = None, timeout_s: int = 60) -> HelmResult:
    """Check a chart. A dependency that is missing in the chart counts as a failure."""
    raise NotImplementedError


async def uninstall(release: str, namespace: str, timeout_s: int = 300) -> HelmResult:
    """Remove a release. A release that helm does not know is not a failure."""
    raise NotImplementedError


async def status(release: str, namespace: str) -> ReleaseStatus | None:
    """Read the status of a release. The result is None when helm does not know the release.

    It raises HelmError when helm cannot read the status.
    """
    raise NotImplementedError
