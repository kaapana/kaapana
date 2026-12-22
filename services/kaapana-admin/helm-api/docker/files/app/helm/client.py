import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from app.helm.exceptions import HelmError
from app.helm.models import HelmFailureReason, HelmReleaseState, HelmReleaseStatus, HelmResult
from app.helm.runner import run

# A Helm uses these time limits in seconds when it is created without others.
#
# The first limit is for the calls that change the cluster: install, upgrade and uninstall. Helm enforces this
# limit itself and then answers with a refusal.
CHANGE_TIMEOUT_S = 300
# The second limit is for the calls that only check or read: dry_run, lint and status. Helm has no time limit of
# its own for them, so the module kills the process at this limit, and the call raises HelmError.
CHECK_TIMEOUT_S = 60
# After the limit of a call that changes the cluster, the process gets these extra seconds, so that helm can
# still give its answer. Only then does the module kill it, and the call raises HelmError.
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
    # The cluster checks an object in several steps, and each step has its own error text.
    r'" is invalid: |failed to create typed patch object|failed to convert new object': (
        HelmFailureReason.INVALID_OBJECT
    ),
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
    manifest: str = ""


class Helm:
    """The `chart` argument is the path of a chart folder or of a chart archive on disk.

    The module does not download charts, so the caller provides each chart as a file.

    The options of each method are keyword-only, so that a new option does not change the existing calls.

    A call without `timeout_s` uses the time limit of this Helm. A call with `timeout_s` uses that limit instead.

    For install and upgrade, a result that is ok means that the cluster accepted the objects of the release. Helm
    does not wait until they are ready, so the pods of the release can still fail to start.

    A result that is not ok means that helm answered and refused the call. Every method raises HelmError when
    helm gives no answer. Helm then could not be started, did not finish in time, was ended by a signal, or
    printed output that cannot be read. After such an error from install, upgrade or uninstall, the state of the
    release is unknown. A call of status reads it.
    """

    def __init__(
        self,
        binary: str = "helm",
        *,
        change_timeout_s: int = CHANGE_TIMEOUT_S,
        check_timeout_s: int = CHECK_TIMEOUT_S,
        grace_s: int = GRACE_S,
    ) -> None:
        self._binary = binary
        self._change_timeout_s = change_timeout_s
        self._check_timeout_s = check_timeout_s
        self._grace_s = grace_s

    async def install(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        """Install a chart as a new release. It does not wait until the objects of the release are ready."""
        limit = self._change_timeout_s if timeout_s is None else timeout_s
        options = ("--timeout", f"{limit}s")
        return await self._apply("install", release, chart, namespace, values_file, limit + self._grace_s, *options)

    async def upgrade(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        """Upgrade a release to the given chart and values. The earlier values of the release are not kept.

        It does not wait until the objects of the release are ready.
        """
        # Without `--reset-values`, helm keeps the earlier values when no values file is given.
        limit = self._change_timeout_s if timeout_s is None else timeout_s
        options = ("--timeout", f"{limit}s", "--reset-values")
        return await self._apply("upgrade", release, chart, namespace, values_file, limit + self._grace_s, *options)

    async def dry_run(
        self,
        release: str,
        chart: Path,
        namespace: str,
        *,
        values_file: Path | None = None,
        timeout_s: int | None = None,
    ) -> HelmResult:
        """Check an install against the cluster without creating anything."""
        limit = self._check_timeout_s if timeout_s is None else timeout_s
        return await self._apply("install", release, chart, namespace, values_file, limit, "--dry-run=server")

    async def lint(self, chart: Path, *, values_file: Path | None = None, timeout_s: int | None = None) -> HelmResult:
        """Check a chart. A dependency that is missing in the chart counts as a failure."""
        arguments = ["lint", "--quiet"]
        if values_file is not None:
            arguments += ["--values", str(values_file)]
        arguments += ["--", str(chart)]
        limit = self._check_timeout_s if timeout_s is None else timeout_s
        returncode, stdout, stderr = await run(self._binary, *arguments, timeout_s=limit)
        if returncode == 0:
            # Helm only warns about a dependency that is missing in the chart, but it refuses to install such a chart.
            missing = [line for line in stdout.splitlines() if "missing these dependencies" in line]
            return _refused("\n".join(missing)) if missing else HelmResult(ok=True, message="")
        # Helm prints a heading before the findings. The heading is not a finding.
        findings = "\n".join(line for line in stdout.splitlines() if not line.startswith("==> Linting")).strip()
        return _refused(findings or stderr)

    async def uninstall(self, release: str, namespace: str, *, timeout_s: int | None = None) -> HelmResult:
        """Remove a release. A release that helm does not know is not a failure."""
        limit = self._change_timeout_s if timeout_s is None else timeout_s
        arguments = ["uninstall", "--namespace", namespace, "--timeout", f"{limit}s", "--", release]
        returncode, _, stderr = await run(self._binary, *arguments, timeout_s=limit + self._grace_s)
        # The module recognises a missing release itself. With `--ignore-not-found`, helm also reports success
        # when it may not read the release, although the release then stays installed.
        if returncode == 0 or "release: not found" in stderr:
            return HelmResult(ok=True, message="")
        return _refused(stderr)

    async def status(self, release: str, namespace: str, *, timeout_s: int | None = None) -> HelmReleaseState | None:
        """Read the status of a release. The result is None when helm does not know the release.

        It raises HelmError when helm cannot read the status.
        """
        arguments = ["status", "--namespace", namespace, "--output", "json", "--", release]
        limit = self._check_timeout_s if timeout_s is None else timeout_s
        returncode, stdout, stderr = await run(self._binary, *arguments, timeout_s=limit)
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
