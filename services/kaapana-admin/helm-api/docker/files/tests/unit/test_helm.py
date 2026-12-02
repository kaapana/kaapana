import logging
import shutil
from pathlib import Path

import pytest
from app import helm

from tests.helpers import CHART as VALID_CHART

CHART = Path("chart")

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fake_helm")]


@pytest.fixture
def values_file(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text("message: a, b = c\n")
    return path


async def test_install_returns_the_manifest_with_the_values_of_the_file(values_file):
    result = await helm.install("demo", CHART, "project-1", values_file)

    assert result.ok
    assert result.message == ""
    assert "message: a, b = c" in result.manifest


async def test_install_without_a_values_file_uses_the_defaults_of_the_chart():
    result = await helm.install("demo", CHART, "project-1")

    assert result.ok
    assert "message: default" in result.manifest


async def test_install_of_an_existing_release_reports_the_error_of_helm():
    await helm.install("demo", CHART, "project-1")

    result = await helm.install("demo", CHART, "project-1")

    assert not result.ok
    assert "cannot reuse a name" in result.message
    assert result.manifest is None


async def test_status_of_an_installed_release():
    await helm.install("demo", CHART, "project-1")

    status = await helm.status("demo", "project-1")

    assert status.status == "deployed"
    assert status.revision == 1
    assert "name: demo" in status.manifest


async def test_status_is_none_for_a_release_that_does_not_exist():
    assert await helm.status("demo", "project-1") is None


async def test_status_keeps_releases_of_other_namespaces_apart():
    await helm.install("demo", CHART, "project-1")

    assert await helm.status("demo", "project-2") is None


async def test_status_raises_when_helm_cannot_answer(monkeypatch):
    monkeypatch.setenv("FAKE_HELM_UNREACHABLE", "1")

    with pytest.raises(helm.HelmError, match="cluster unreachable"):
        await helm.status("demo", "project-1")


async def test_upgrade_creates_a_new_revision_with_the_new_values(values_file):
    await helm.install("demo", CHART, "project-1")

    result = await helm.upgrade("demo", CHART, "project-1", values_file)

    assert result.ok
    assert "message: a, b = c" in result.manifest
    assert (await helm.status("demo", "project-1")).revision == 2


async def test_upgrade_without_a_values_file_returns_to_the_defaults_of_the_chart(values_file):
    await helm.install("demo", CHART, "project-1", values_file)

    result = await helm.upgrade("demo", CHART, "project-1")

    assert "message: default" in result.manifest


async def test_upgrade_of_a_missing_release_fails():
    result = await helm.upgrade("demo", CHART, "project-1")

    assert not result.ok
    assert "no deployed releases" in result.message


async def test_dry_run_returns_the_manifest_and_installs_nothing(values_file):
    result = await helm.dry_run("demo", CHART, "project-1", values_file)

    assert result.ok
    assert "message: a, b = c" in result.manifest
    assert await helm.status("demo", "project-1") is None


async def test_uninstall_removes_the_release():
    await helm.install("demo", CHART, "project-1")

    result = await helm.uninstall("demo", "project-1")

    assert result.ok
    assert await helm.status("demo", "project-1") is None


async def test_uninstall_can_be_repeated():
    assert (await helm.uninstall("demo", "project-1")).ok


async def test_a_failed_uninstall_reports_the_error_of_helm(monkeypatch):
    monkeypatch.setenv("FAKE_HELM_UNREACHABLE", "1")

    result = await helm.uninstall("demo", "project-1")

    assert not result.ok
    assert "cluster unreachable" in result.message


async def test_lint_passes_a_valid_chart():
    assert await helm.lint(VALID_CHART) == helm.HelmResult(ok=True, message="")


async def test_lint_reports_the_findings_of_helm(tmp_path):
    chart = shutil.copytree(VALID_CHART, tmp_path / "chart")
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: jupyterlab\n")

    result = await helm.lint(chart)

    assert not result.ok
    assert result.message.startswith("[ERROR] Chart.yaml: version is required")


async def test_a_command_that_hangs_is_stopped_and_reported_as_failed(monkeypatch):
    monkeypatch.setenv("FAKE_HELM_HANGS", "1")
    monkeypatch.setattr(helm, "READ_ONLY_TIMEOUT_S", 0.5)

    result = await helm.dry_run("demo", CHART, "project-1")

    assert not result.ok
    assert result.message == "helm install did not finish within 0.5 seconds."


async def test_status_raises_when_helm_hangs(monkeypatch):
    monkeypatch.setenv("FAKE_HELM_HANGS", "1")
    monkeypatch.setattr(helm, "READ_ONLY_TIMEOUT_S", 0.5)

    with pytest.raises(helm.HelmError, match="did not finish"):
        await helm.status("demo", "project-1")


UNREADABLE_OUTPUTS = pytest.mark.parametrize("output", ["WARNING: this is not JSON", "{}"], ids=["not JSON", "empty"])


@UNREADABLE_OUTPUTS
async def test_install_reports_output_that_it_cannot_read(monkeypatch, output):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", output)

    result = await helm.install("demo", CHART, "project-1")

    assert not result.ok
    assert result.message == "helm install succeeded, but its output could not be read."


@UNREADABLE_OUTPUTS
async def test_status_raises_on_output_that_it_cannot_read(monkeypatch, output):
    monkeypatch.setenv("FAKE_HELM_OUTPUT", output)

    with pytest.raises(helm.HelmError, match="its output could not be read"):
        await helm.status("demo", "project-1")


async def test_every_call_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="app.helm")

    await helm.status("demo", "project-1")

    assert "helm status demo --namespace project-1 --output json exited with code 1" in caplog.text
