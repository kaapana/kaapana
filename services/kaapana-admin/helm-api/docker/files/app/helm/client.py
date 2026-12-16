import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from app.helm.exceptions import HelmError
from app.helm.models import HelmFailureReason, HelmReleaseState, HelmReleaseStatus, HelmResult
from app.helm.runner import run

# Helm enforces the time limit of an install, an upgrade and an uninstall itself. The process gets these extra
# seconds before it is killed, so that helm can report the timeout itself. For the other calls, helm has no
# time limit of its own, and the process is killed at the time limit.
GRACE_S = 30

# Helm reports every refusal with the same exit code, so only its error text tells the reasons apart. The first
# pattern that matches decides. An unreachable cluster comes before the time limit, because the error text of a
# cluster that does not respond can contain both.
_REASONS = {
    r"cannot reuse a name that is still in use": HelmFailureReason.NAME_IN_USE,
    r"has no deployed releases": HelmFailureReason.NOT_DEPLOYED,
    r"another operation \(install/upgrade/rollback\) is in progress": HelmFailureReason.OPERATION_IN_PROGRESS,
    r"cluster unreachable": HelmFailureReason.CLUSTER_UNREACHABLE,
    r'namespaces "[^"]+" not found': HelmFailureReason.NAMESPACE_NOT_FOUND,
    r"is forbidden: User": HelmFailureReason.NO_PERMISSION,
    r"exceeded quota": HelmFailureReason.QUOTA_EXCEEDED,
    r"exists and cannot be imported into the current release": HelmFailureReason.OBJECT_EXISTS,
    r"values don't meet the specifications of the schema": HelmFailureReason.INVALID_VALUES,
    r"context deadline exceeded": HelmFailureReason.TIMED_OUT,
}


def _refused(message: str) -> HelmResult:
    patterns = (reason for pattern, reason in _REASONS.items() if re.search(pattern, message))
    return HelmResult(ok=False, message=message, reason=next(patterns, HelmFailureReason.UNKNOWN))


# These models describe the JSON output of helm, which also has many fields that the module does not use.
class _HelmInfo(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    status: HelmReleaseStatus


class _HelmRelease(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    info: _HelmInfo
    version: int
    # Helm leaves out the manifest when the chart renders no objects.
    manifest: str = ""


class Helm:
    """The chart argument is the path of a chart folder or of a chart archive on disk.

    The module does not download charts, so the caller provides each chart as a file.

    The options of each method are keyword-only, so that a new option does not change the existing calls.

    A result that is not ok means that helm answered and refused the call. Every method raises HelmError when
    helm gives no answer. Helm then could not be started, did not finish in time, was ended by a signal, or
    printed output that cannot be read. After such an error from install, upgrade or uninstall, the state of the
    release is unknown. A call of status reads it.
    """

    def __init__(self, binary: str = "helm") -> None:
        self._binary = binary

    async def install(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 300
    ) -> HelmResult:
        """Install a chart as a new release. It does not wait until the objects of the release are ready."""
        return await self._apply(
            "install", release, chart, namespace, values_file, timeout_s + GRACE_S, "--timeout", f"{timeout_s}s"
        )

    async def upgrade(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 300
    ) -> HelmResult:
        """Upgrade a release to the given chart and values. The earlier values of the release are not kept."""
        # Without `--reset-values`, helm keeps the earlier values when no values file is given.
        options = ("--timeout", f"{timeout_s}s", "--reset-values")
        return await self._apply("upgrade", release, chart, namespace, values_file, timeout_s + GRACE_S, *options)

    async def dry_run(
        self, release: str, chart: Path, namespace: str, *, values_file: Path | None = None, timeout_s: int = 60
    ) -> HelmResult:
        """Check an install against the cluster without creating anything."""
        return await self._apply("install", release, chart, namespace, values_file, timeout_s, "--dry-run=server")

    async def lint(self, chart: Path, *, values_file: Path | None = None, timeout_s: int = 60) -> HelmResult:
        """Check a chart. A dependency that is missing in the chart counts as a failure."""
        arguments = ["lint", "--quiet"]
        if values_file is not None:
            arguments += ["--values", str(values_file)]
        arguments += ["--", str(chart)]
        returncode, stdout, stderr = await run(self._binary, *arguments, timeout_s=timeout_s)
        if returncode == 0:
            # Helm only warns about a dependency that is missing in the chart, but it refuses to install such a chart.
            missing = [line for line in stdout.splitlines() if "missing these dependencies" in line]
            return _refused("\n".join(missing)) if missing else HelmResult(ok=True, message="")
        # Helm prints a heading before the findings. The heading is not a finding.
        findings = "\n".join(line for line in stdout.splitlines() if not line.startswith("==> Linting")).strip()
        return _refused(findings or stderr)

    async def uninstall(self, release: str, namespace: str, *, timeout_s: int = 300) -> HelmResult:
        """Remove a release. A release that helm does not know is not a failure."""
        arguments = ["uninstall", "--namespace", namespace, "--timeout", f"{timeout_s}s", "--", release]
        returncode, _, stderr = await run(self._binary, *arguments, timeout_s=timeout_s + GRACE_S)
        # The module recognises a missing release itself. With `--ignore-not-found`, helm also reports success
        # when it may not read the release, although the release then stays installed.
        if returncode == 0 or "release: not found" in stderr:
            return HelmResult(ok=True, message="")
        return _refused(stderr)

    async def status(self, release: str, namespace: str, *, timeout_s: int = 60) -> HelmReleaseState | None:
        """Read the status of a release. The result is None when helm does not know the release.

        It raises HelmError when helm cannot read the status.
        """
        arguments = ["status", "--namespace", namespace, "--output", "json", "--", release]
        returncode, stdout, stderr = await run(self._binary, *arguments, timeout_s=timeout_s)
        if returncode != 0:
            if "release: not found" in stderr:
                return None
            raise HelmError(stderr)
        try:
            output = _HelmRelease.model_validate_json(stdout)
        except ValidationError as error:
            raise HelmError("helm status succeeded, but its output could not be read.") from error
        return HelmReleaseState(status=output.info.status, revision=output.version, manifest=output.manifest)

    async def _apply(
        self,
        command: str,
        release: str,
        chart: Path,
        namespace: str,
        values_file: Path | None,
        timeout_s: float,
        *options: str,
    ) -> HelmResult:
        arguments = [command, "--namespace", namespace, "--output", "json", *options]
        # The values go in as a file, because `--set` splits its argument at commas and guesses the types.
        if values_file is not None:
            arguments += ["--values", str(values_file)]
        # Helm never reads an argument after `--` as a flag, so a release or chart name that starts with a dash stays a name.
        arguments += ["--", release, str(chart)]
        returncode, stdout, stderr = await run(self._binary, *arguments, timeout_s=timeout_s)
        if returncode != 0:
            return _refused(stderr)
        try:
            output = _HelmRelease.model_validate_json(stdout)
        except ValidationError as error:
            raise HelmError(f"helm {command} succeeded, but its output could not be read.") from error
        return HelmResult(ok=True, message="", manifest=output.manifest or None)
