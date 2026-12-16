from dataclasses import dataclass
from pathlib import Path

import yaml
from app.helm import HelmError, HelmFailureReason, HelmReleaseState, HelmReleaseStatus, HelmResult

METHODS = ("install", "upgrade", "dry_run", "lint", "uninstall", "status")


@dataclass(frozen=True)
class Call:
    """This is one call of a method of FakeHelm.

    An argument that the method does not have is None. `chart_files` is None if the chart is not a folder.
    """

    method: str
    release: str | None
    chart: Path | None
    namespace: str | None
    values: dict | None
    timeout_s: int | None
    chart_files: list[str] | None


def _files(chart: Path | None) -> list[str] | None:
    """List the files and folders of a chart folder. A chart archive is not unpacked, so it has no list."""
    if chart is None or not chart.is_dir():
        return None
    return sorted(path.relative_to(chart).as_posix() for path in chart.rglob("*"))


def _manifest(release: str) -> str:
    return f"kind: ConfigMap\nmetadata:\n  name: {release}\n"


class FakeHelm:
    """This class stands in for the helm module in the tests of the code that calls it.

    It does not run helm. It keeps the releases in memory, so that a status after an install finds the release.
    It follows two rules of helm, because a caller can break them by mistake: an install needs a release name
    that is free, and an upgrade needs a release that exists.
    A test that needs another answer sets a result in `results` or an error in `errors`.
    """

    def __init__(self) -> None:
        self.calls: list[Call] = []
        # The key has the order of the arguments of the methods, which is the release and then the namespace.
        self.releases: dict[tuple[str, str], HelmReleaseState] = {}
        # The key is the name of a method. Every call of that method returns the result or raises the error.
        self.results: dict[str, HelmResult] = {}
        self.errors: dict[str, HelmError] = {}

    async def install(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        result = self._call("install", release, chart, namespace, values_file, timeout_s)
        if result.ok:
            self._deploy(release, namespace)
        return result

    async def upgrade(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        result = self._call("upgrade", release, chart, namespace, values_file, timeout_s)
        if result.ok:
            self._deploy(release, namespace)
        return result

    async def dry_run(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        return self._call("dry_run", release, chart, namespace, values_file, timeout_s)

    async def lint(self, chart: Path, *, values_file: Path | None = None, timeout_s: int | None = None) -> HelmResult:
        return self._call("lint", None, chart, None, values_file, timeout_s)

    async def uninstall(self, release: str, namespace: str, *, timeout_s: int | None = None) -> HelmResult:
        result = self._call("uninstall", release, None, namespace, None, timeout_s)
        if result.ok:
            self.releases.pop((release, namespace), None)
        return result

    async def status(self, release: str, namespace: str, *, timeout_s: int | None = None) -> HelmReleaseState | None:
        self._call("status", release, None, namespace, None, timeout_s)
        return self.releases.get((release, namespace))

    def _call(
        self,
        method: str,
        release: str | None,
        chart: Path | None,
        namespace: str | None,
        values_file: Path | None,
        timeout_s: int | None,
    ) -> HelmResult:
        self._check_what_the_test_set()
        # The values are read and the files of the chart are listed during the call, because the caller may delete
        # the values file and the chart folder afterwards.
        values = yaml.safe_load(values_file.read_text()) if values_file is not None else None
        self.calls.append(Call(method, release, chart, namespace, values, timeout_s, _files(chart)))
        if method in self.errors:
            raise self.errors[method]
        if method in self.results:
            return self.results[method]
        return self._answer_of_helm(method, release, namespace)

    def _check_what_the_test_set(self) -> None:
        # Without these checks, an entry that has no effect would be ignored and the test would pass by mistake.
        unknown = (set(self.results) | set(self.errors)) - set(METHODS)
        assert not unknown, f"FakeHelm has no methods named {sorted(unknown)}."
        assert "status" not in self.results, "status returns no result. Set the state of the release in `releases`."

    def _answer_of_helm(self, method: str, release: str | None, namespace: str | None) -> HelmResult:
        exists = (release, namespace) in self.releases
        # Helm accepts a dry run of a release name that is in use. Only the install itself refuses it.
        if method == "install" and exists:
            message = "INSTALLATION FAILED: cannot reuse a name that is still in use"
            return HelmResult(ok=False, message=message, reason=HelmFailureReason.NAME_IN_USE)
        if method == "upgrade" and not exists:
            message = f'UPGRADE FAILED: "{release}" has no deployed releases'
            return HelmResult(ok=False, message=message, reason=HelmFailureReason.NOT_DEPLOYED)
        if method in ("install", "upgrade", "dry_run"):
            return HelmResult(ok=True, message="", manifest=_manifest(release))
        return HelmResult(ok=True, message="")

    def _deploy(self, release: str, namespace: str) -> None:
        earlier = self.releases.get((release, namespace))
        revision = earlier.revision + 1 if earlier else 1
        self.releases[release, namespace] = HelmReleaseState(
            status=HelmReleaseStatus.DEPLOYED, revision=revision, manifest=_manifest(release)
        )
