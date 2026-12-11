from pathlib import Path

from app.helm.models import HelmReleaseState, HelmResult


class Helm:
    """The chart argument is the path of a chart folder or of a chart archive on disk.

    The module does not download charts, so the caller provides each chart as a file.

    The options of each method are keyword-only, so that a new option does not change the existing calls.
    """

    async def install(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 300
    ) -> HelmResult:
        """Install a chart as a new release. It does not wait until the objects of the release are ready."""
        raise NotImplementedError

    async def upgrade(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 300
    ) -> HelmResult:
        """Upgrade a release to the given chart and values. The earlier values of the release are not kept."""
        raise NotImplementedError

    async def dry_run(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 60
    ) -> HelmResult:
        """Check an install against the cluster without creating anything."""
        raise NotImplementedError

    async def lint(self, chart: Path, *, values_file: Path | None = None, timeout_s: int = 60) -> HelmResult:
        """Check a chart. A dependency that is missing in the chart counts as a failure."""
        raise NotImplementedError

    async def uninstall(self, release: str, namespace: str, *, timeout_s: int = 300) -> HelmResult:
        """Remove a release. A release that helm does not know is not a failure."""
        raise NotImplementedError

    async def status(self, release: str, namespace: str, *, timeout_s: int = 60) -> HelmReleaseState | None:
        """Read the status of a release. The result is None when helm does not know the release.

        It raises HelmError when helm cannot read the status.
        """
        raise NotImplementedError
