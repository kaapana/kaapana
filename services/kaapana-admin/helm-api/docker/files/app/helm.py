"""This module is the only code that calls the `helm` command line tool."""

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

HELM_PATH = os.getenv("HELM_PATH", "helm")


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


async def _run(*arguments: str) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        HELM_PATH, *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    return process.returncode, stdout.decode(), stderr.decode().strip()


async def _apply(
    command: str, release: str, chart: Path, namespace: str, values_file: Path | None, *options: str
) -> HelmResult:
    arguments = [command, release, str(chart), "--namespace", namespace, "--output", "json", *options]
    # The values go in as a file, because `--set` splits its argument at commas and guesses the types.
    if values_file is not None:
        arguments += ["--values", str(values_file)]
    returncode, stdout, stderr = await _run(*arguments)
    if returncode != 0:
        return HelmResult(ok=False, message=stderr)
    return HelmResult(ok=True, message="", manifest=json.loads(stdout)["manifest"])


async def install(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    """Install a chart as a new release. It does not wait until the objects of the release are ready."""
    return await _apply("install", release, chart, namespace, values_file, "--timeout", f"{timeout_s}s")


async def upgrade(
    release: str, chart: Path, namespace: str, values_file: Path | None = None, timeout_s: int = 300
) -> HelmResult:
    # Without this option, helm keeps the earlier values when no values file is given.
    return await _apply(
        "upgrade", release, chart, namespace, values_file, "--timeout", f"{timeout_s}s", "--reset-values"
    )


async def dry_run(release: str, chart: Path, namespace: str, values_file: Path | None = None) -> HelmResult:
    return await _apply("install", release, chart, namespace, values_file, "--dry-run=server")


async def uninstall(release: str, namespace: str) -> HelmResult:
    returncode, _, stderr = await _run("uninstall", release, "--namespace", namespace, "--ignore-not-found")
    return HelmResult(ok=returncode == 0, message=stderr if returncode != 0 else "")


async def status(release: str, namespace: str) -> ReleaseStatus | None:
    returncode, stdout, stderr = await _run("status", release, "--namespace", namespace, "--output", "json")
    if returncode != 0:
        if "release: not found" in stderr:
            return None
        raise HelmError(stderr)
    release_json = json.loads(stdout)
    return ReleaseStatus(
        status=release_json["info"]["status"], revision=release_json["version"], manifest=release_json["manifest"]
    )
