"""These tests run the real helm binary against a real cluster and remove their releases again.

They need a kubeconfig and a namespace in which the caller may create objects. The environment variable
HELM_API_TEST_NAMESPACE names it. The account also needs the right to act as another user.
"""

import os
import shutil
import uuid

import pytest
import pytest_asyncio
from app.helm import Helm, HelmFailureReason, HelmReleaseStatus, HelmResult

from tests.helpers import CHART, TRICKY_VALUE

NAMESPACE = os.environ.get("HELM_API_TEST_NAMESPACE")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("helm") is None, reason="The helm binary is not installed."),
    pytest.mark.skipif(not NAMESPACE, reason="HELM_API_TEST_NAMESPACE is not set."),
]

helm = Helm()


@pytest_asyncio.fixture
async def release():
    """Each test gets its own release name. A release left behind by an earlier run then cannot disturb it."""
    name = f"helm-api-test-{uuid.uuid4().hex[:8]}"
    yield name
    await helm.uninstall(name, NAMESPACE)


@pytest.fixture
def values_file(tmp_path):
    path = tmp_path / "values.yaml"
    path.write_text(f"data:\n  projectFolder: {TRICKY_VALUE}\n")
    return path


async def test_install_creates_a_release_with_the_values_of_the_file(release, values_file):
    result = await helm.install(release, CHART, NAMESPACE, values_file=values_file)

    assert result.ok
    assert result.message == ""
    assert f'projectFolder: "{TRICKY_VALUE}"' in result.manifest
    assert (await helm.status(release, NAMESPACE)).status is HelmReleaseStatus.DEPLOYED


async def test_status_of_an_installed_release(release):
    await helm.install(release, CHART, NAMESPACE)

    status = await helm.status(release, NAMESPACE)

    assert status.status is HelmReleaseStatus.DEPLOYED
    assert status.revision == 1
    assert f"name: {release}" in status.manifest


async def test_status_is_none_for_a_release_that_does_not_exist(release):
    assert await helm.status(release, NAMESPACE) is None


async def test_upgrade_creates_a_new_revision_with_the_new_values(release, values_file):
    await helm.install(release, CHART, NAMESPACE)

    result = await helm.upgrade(release, CHART, NAMESPACE, values_file=values_file)

    assert result.ok
    assert f'projectFolder: "{TRICKY_VALUE}"' in result.manifest
    assert (await helm.status(release, NAMESPACE)).revision == 2


async def test_upgrade_without_a_values_file_returns_to_the_defaults_of_the_chart(release, values_file):
    await helm.install(release, CHART, NAMESPACE, values_file=values_file)

    result = await helm.upgrade(release, CHART, NAMESPACE)

    assert result.ok
    assert 'projectFolder: "/"' in result.manifest


async def test_dry_run_returns_the_manifest_and_installs_nothing(release, values_file):
    result = await helm.dry_run(release, CHART, NAMESPACE, values_file=values_file)

    assert result.ok
    assert f'projectFolder: "{TRICKY_VALUE}"' in result.manifest
    assert await helm.status(release, NAMESPACE) is None


async def test_uninstall_removes_the_release(release):
    assert (await helm.install(release, CHART, NAMESPACE)).ok

    result = await helm.uninstall(release, NAMESPACE)

    assert result.ok
    assert await helm.status(release, NAMESPACE) is None


async def test_uninstall_of_a_release_that_does_not_exist_is_not_a_failure(release):
    assert (await helm.uninstall(release, NAMESPACE)).ok


async def test_uninstall_by_an_account_without_rights_is_refused(release, monkeypatch):
    await helm.install(release, CHART, NAMESPACE)
    monkeypatch.setenv("HELM_KUBEASUSER", "helm-api-test-account-without-rights")

    result = await helm.uninstall(release, NAMESPACE)

    monkeypatch.delenv("HELM_KUBEASUSER")
    assert not result.ok
    assert result.reason is HelmFailureReason.NO_PERMISSION
    assert (await helm.status(release, NAMESPACE)).status is HelmReleaseStatus.DEPLOYED


async def test_install_of_a_chart_that_renders_nothing_succeeds(release, tmp_path):
    chart = tmp_path / "empty"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: empty\nversion: 0.1.0\n")

    result = await helm.install(release, chart, NAMESPACE)

    assert result == HelmResult(ok=True, message="", manifest=None)
    assert (await helm.status(release, NAMESPACE)).manifest == ""


async def test_install_refuses_a_release_name_that_starts_with_a_dash():
    # If helm read this name as a flag, it would only render the chart. A wrong call then leaves no release behind.
    result = await helm.install("--dry-run", CHART, NAMESPACE)

    assert not result.ok
    assert "invalid release name" in result.message
