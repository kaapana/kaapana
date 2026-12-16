import asyncio
import json
import logging
import os
from pathlib import Path

import pytest
from app.helm import Helm, HelmError, HelmReleaseStatus, HelmResult

from tests.helpers import CHART, TRICKY_VALUE

FAKE_HELM = Path(__file__).parent.parent / "fake_helm.py"

pytestmark = pytest.mark.asyncio


@pytest.fixture
def helm(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
    return Helm(binary=str(FAKE_HELM))


@pytest.fixture
def values_file(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text(f"message: {TRICKY_VALUE}\n")
    return path


@pytest.fixture
def pid_file(tmp_path, monkeypatch):
    path = tmp_path / "helm.pid"
    monkeypatch.setenv("FAKE_HELM_HANGS", str(path))
    return path


def assert_stopped(pid_file):
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_install_returns_the_manifest_with_the_values_of_the_file(helm, values_file):
    result = await helm.install("demo", CHART, "project-1", values_file=values_file)

    assert result.ok
    assert result.message == ""
    assert TRICKY_VALUE in result.manifest


async def test_install_of_an_existing_release_reports_the_error_of_helm(helm):
    await helm.install("demo", CHART, "project-1")

    result = await helm.install("demo", CHART, "project-1")

    assert not result.ok
    assert "cannot reuse a name" in result.message
    assert result.manifest is None


async def test_status_of_an_installed_release(helm):
    await helm.install("demo", CHART, "project-1")

    status = await helm.status("demo", "project-1")

    assert status.status is HelmReleaseStatus.DEPLOYED
    assert status.revision == 1
    assert "name: demo" in status.manifest


async def test_status_keeps_releases_of_other_namespaces_apart(helm):
    assert (await helm.install("demo", CHART, "project-1")).ok

    assert await helm.status("demo", "project-2") is None


async def test_status_raises_when_helm_cannot_answer(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_UNREACHABLE", "1")

    with pytest.raises(HelmError, match="cluster unreachable"):
        await helm.status("demo", "project-1")


async def test_upgrade_creates_a_new_revision_with_the_new_values(helm, values_file):
    await helm.install("demo", CHART, "project-1")

    result = await helm.upgrade("demo", CHART, "project-1", values_file=values_file)

    assert result.ok
    assert TRICKY_VALUE in result.manifest
    assert (await helm.status("demo", "project-1")).revision == 2


async def test_upgrade_without_a_values_file_returns_to_the_defaults_of_the_chart(helm, values_file):
    await helm.install("demo", CHART, "project-1", values_file=values_file)

    result = await helm.upgrade("demo", CHART, "project-1")

    assert result.ok
    assert "message: default" in result.manifest


async def test_dry_run_returns_the_manifest_and_installs_nothing(helm, values_file):
    result = await helm.dry_run("demo", CHART, "project-1", values_file=values_file)

    assert result.ok
    assert TRICKY_VALUE in result.manifest
    assert await helm.status("demo", "project-1") is None


async def test_uninstall_removes_the_release(helm):
    assert (await helm.install("demo", CHART, "project-1")).ok

    result = await helm.uninstall("demo", "project-1")

    assert result == HelmResult(ok=True, message="")
    assert await helm.status("demo", "project-1") is None


async def test_uninstall_of_a_release_that_does_not_exist_is_not_a_failure(helm):
    assert await helm.uninstall("demo", "project-1") == HelmResult(ok=True, message="")


async def test_a_failed_uninstall_reports_the_error_of_helm(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_UNREACHABLE", "1")

    result = await helm.uninstall("demo", "project-1")

    assert not result.ok
    assert "cluster unreachable" in result.message


async def test_a_command_that_hangs_is_stopped_and_raises(helm, pid_file):
    # Unlike install, upgrade and uninstall, dry_run gets no extra seconds on top of timeout_s, so this test takes
    # one second.
    with pytest.raises(HelmError, match="helm install did not finish within 1 seconds."):
        await helm.dry_run("demo", CHART, "project-1", timeout_s=1)

    assert_stopped(pid_file)


async def test_lint_raises_when_helm_hangs(helm, pid_file):
    with pytest.raises(HelmError, match="helm lint did not finish within 1 seconds."):
        await helm.lint(CHART, timeout_s=1)

    assert_stopped(pid_file)


async def test_a_check_without_a_time_limit_uses_the_limit_of_the_helm(tmp_path, monkeypatch, pid_file):
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
    helm = Helm(binary=str(FAKE_HELM), check_timeout_s=1)

    with pytest.raises(HelmError, match="helm install did not finish within 1 seconds."):
        await helm.dry_run("demo", CHART, "project-1")


async def test_a_change_without_a_time_limit_gives_helm_the_limit_of_the_helm(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
    caplog.set_level(logging.INFO, logger="app.helm")
    helm = Helm(binary=str(FAKE_HELM), change_timeout_s=7)

    await helm.install("demo", CHART, "project-1")

    assert "--timeout 7s" in caplog.text


async def test_a_change_is_stopped_after_its_time_limit_and_the_grace_period(tmp_path, monkeypatch, pid_file):
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
    helm = Helm(binary=str(FAKE_HELM), change_timeout_s=1, grace_s=1)

    with pytest.raises(HelmError, match="helm install did not finish within 2 seconds."):
        await helm.install("demo", CHART, "project-1")


async def test_a_call_raises_when_helm_cannot_be_started(tmp_path):
    helm = Helm(binary=str(tmp_path / "helm-that-does-not-exist"))

    with pytest.raises(HelmError, match="helm cannot be started"):
        await helm.install("demo", CHART, "project-1")


async def test_a_call_raises_when_a_signal_ends_helm(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_SIGNAL", "1")

    with pytest.raises(HelmError, match="helm uninstall was ended by signal 9."):
        await helm.uninstall("demo", "project-1")


async def test_a_cancelled_call_stops_helm(helm, pid_file):
    call = asyncio.create_task(helm.install("demo", CHART, "project-1"))
    async with asyncio.timeout(5):
        while not pid_file.exists():
            await asyncio.sleep(0.05)

    call.cancel()

    with pytest.raises(asyncio.CancelledError):
        await call
    assert_stopped(pid_file)


@pytest.mark.parametrize(
    "output",
    [
        "WARNING: this is not JSON",
        "{}",
        '{"info": {"status": "deployed"}, "version": "1"}',
        '{"info": {"status": "paused"}, "version": 1}',
    ],
    ids=["not JSON", "empty", "version as text", "unknown status"],
)
async def test_install_raises_on_output_that_it_cannot_read(helm, monkeypatch, output):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", output)

    with pytest.raises(HelmError, match="helm install succeeded, but its output could not be read."):
        await helm.install("demo", CHART, "project-1")


async def test_status_raises_on_output_that_it_cannot_read(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", "WARNING: this is not JSON")

    with pytest.raises(HelmError, match="its output could not be read"):
        await helm.status("demo", "project-1")


async def test_install_returns_the_manifest_of_helm_unchanged(helm, monkeypatch):
    manifest = "kind: ConfigMap\nmetadata:\n  name: demo\n"
    output = {"info": {"status": "deployed"}, "version": 1, "manifest": manifest}
    monkeypatch.setenv("FAKE_HELM_OUTPUT", json.dumps(output))

    result = await helm.install("demo", CHART, "project-1")

    assert result == HelmResult(ok=True, message="", manifest=manifest)


NOTHING_RENDERED = json.dumps({"info": {"status": "deployed"}, "version": 1})


async def test_install_of_a_chart_that_renders_nothing_succeeds_without_a_manifest(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", NOTHING_RENDERED)

    result = await helm.install("demo", CHART, "project-1")

    assert result == HelmResult(ok=True, message="", manifest=None)


async def test_status_of_a_release_that_renders_nothing_has_an_empty_manifest(helm, monkeypatch):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", NOTHING_RENDERED)

    status = await helm.status("demo", "project-1")

    assert status.manifest == ""


async def test_a_call_is_logged_with_its_exit_code(helm, caplog):
    caplog.set_level(logging.INFO, logger="app.helm")

    # The release does not exist, so helm exits with code 1.
    await helm.status("demo", "project-1")

    assert "helm status" in caplog.text
    assert "exited with code 1" in caplog.text
