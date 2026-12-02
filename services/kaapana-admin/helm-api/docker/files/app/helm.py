"""This module is the only code that calls the `helm` command line tool."""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

HELM_PATH = os.getenv("HELM_PATH", "helm")

# Seconds the helm process may run past helm's own `--timeout` before it is killed.
GRACE_S = 30

READ_ONLY_TIMEOUT_S = 60

logger = logging.getLogger(__name__)


class HelmError(Exception):
    """Raised when the status of a release cannot be read."""


@dataclass(frozen=True)
class HelmResult:
    ok: bool
    message: str
    manifest: str | None = None


@dataclass(frozen=True)
class ReleaseStatus:
    status: str
    revision: int
    manifest: str


async def _run(*arguments: str, timeout_s: float) -> tuple[int | None, str, str]:
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        HELM_PATH, *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_s)
        returncode, error = process.returncode, stderr.decode().strip()
    except TimeoutError:
        # A timeout is a failure, whatever exit code helm has by then.
        returncode, stdout = None, b""
        error = f"helm {arguments[0]} did not finish within {timeout_s:g} seconds."
    finally:
        # Kill a helm process that still runs after a timeout or a cancelled request, so that it stops using the CPU.
        if process.returncode is None:
            process.kill()
            await process.wait()
    logger.info("helm %s exited with code %s after %.1f s", " ".join(arguments), returncode, time.monotonic() - started)
    return returncode, stdout.decode(), error


async def _apply(
    command: str, release: str, chart: Path, namespace: str, values_file: Path | None, timeout_s: float, *options: str
) -> HelmResult:
    arguments = [command, release, str(chart), "--namespace", namespace, "--output", "json", *options]
    # The values go in as a file, because `--set` splits its argument at commas and guesses the types.
    if values_file is not None:
        arguments += ["--values", str(values_file)]
    returncode, stdout, stderr = await _run(*arguments, timeout_s=timeout_s)
    if returncode != 0:
        return HelmResult(ok=False, message=stderr)
    try:
        manifest = json.loads(stdout)["manifest"]
    except (ValueError, KeyError, TypeError):
        return HelmResult(ok=False, message=f"helm {command} succeeded, but its output could not be read.")
    return HelmResult(ok=True, message="", manifest=manifest)


async def install(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    """Install a chart as a new release. It does not wait until the objects of the release are ready."""
    return await _apply(
        "install", release, chart, namespace, values_file, timeout_s + GRACE_S, "--timeout", f"{timeout_s}s"
    )


async def upgrade(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    # Without `--reset-values`, helm keeps the earlier values when no values file is given.
    options = ("--timeout", f"{timeout_s}s", "--reset-values")
    return await _apply("upgrade", release, chart, namespace, values_file, timeout_s + GRACE_S, *options)


async def dry_run(release: str, chart: Path, namespace: str, values_file: Path | None = None) -> HelmResult:
    return await _apply("install", release, chart, namespace, values_file, READ_ONLY_TIMEOUT_S, "--dry-run=server")


async def lint(chart: Path, values_file: Path | None = None, timeout_s: int = 60) -> HelmResult:
    arguments = ["lint", "--quiet", str(chart)]
    if values_file is not None:
        arguments += ["--values", str(values_file)]
    returncode, stdout, stderr = await _run(*arguments, timeout_s=timeout_s)
    if returncode == 0:
        return HelmResult(ok=True, message="")
    # Helm prints a heading before the findings. The heading is not a finding.
    findings = "\n".join(line for line in stdout.splitlines() if not line.startswith("==> Linting")).strip()
    return HelmResult(ok=False, message=findings or stderr)


async def uninstall(release: str, namespace: str, timeout_s: int = 300) -> HelmResult:
    returncode, _, stderr = await _run(
        "uninstall",
        release,
        "--namespace",
        namespace,
        "--ignore-not-found",
        "--timeout",
        f"{timeout_s}s",
        timeout_s=timeout_s + GRACE_S,
    )
    return HelmResult(ok=returncode == 0, message=stderr if returncode != 0 else "")


async def status(release: str, namespace: str) -> ReleaseStatus | None:
    returncode, stdout, stderr = await _run(
        "status", release, "--namespace", namespace, "--output", "json", timeout_s=READ_ONLY_TIMEOUT_S
    )
    if returncode != 0:
        if "release: not found" in stderr:
            return None
        raise HelmError(stderr)
    try:
        release_json = json.loads(stdout)
        return ReleaseStatus(
            status=release_json["info"]["status"], revision=release_json["version"], manifest=release_json["manifest"]
        )
    except (ValueError, KeyError, TypeError) as error:
        raise HelmError("helm status succeeded, but its output could not be read.") from error
