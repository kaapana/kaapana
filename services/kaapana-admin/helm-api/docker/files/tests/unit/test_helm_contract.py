"""These tests describe the behaviour of the helm module that its callers rely on.

Each test runs against the fake helm module and against the helm module with the fake helm binary. The tests
that need one namespace only also run against the helm module with the real helm on a cluster. The first two
have to behave like the third, because the tests of the callers use them in its place.

The run on a cluster needs the helm binary, a kubeconfig and a namespace in which the tests may create
objects. The environment variable HELM_API_TEST_NAMESPACE names this namespace.
"""

import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from app.helm import Helm, HelmFailureReason, HelmReleaseStatus, HelmResult

from tests.fake_helm_module import FakeHelm
from tests.helpers import CHART

FAKE_HELM_BINARY = Path(__file__).parent.parent / "fake_helm.py"
NAMESPACE = os.environ.get("HELM_API_TEST_NAMESPACE")

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True)
class Target:
    helm: Helm | FakeHelm
    release: str
    namespace: str
    # The run on a cluster has one namespace only.
    other_namespace: str | None


@pytest_asyncio.fixture(params=["fake helm module", "fake helm binary", "cluster"])
async def target(request, tmp_path, monkeypatch):
    if request.param == "fake helm module":
        yield Target(FakeHelm(), "demo", "project-1", "project-2")
    elif request.param == "fake helm binary":
        monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
        yield Target(Helm(binary=str(FAKE_HELM_BINARY)), "demo", "project-1", "project-2")
    elif shutil.which("helm") is None or not NAMESPACE:
        pytest.skip("The helm binary is not installed or HELM_API_TEST_NAMESPACE is not set.")
    else:
        # Each test gets its own release name. A release left behind by an earlier run then cannot disturb it.
        cluster = Target(Helm(), f"helm-api-test-{uuid.uuid4().hex[:8]}", NAMESPACE, None)
        yield cluster
        await cluster.helm.uninstall(cluster.release, cluster.namespace)


async def test_a_release_has_no_status_before_its_install(target):
    assert await target.helm.status(target.release, target.namespace) is None


async def test_an_installed_release_is_deployed_in_revision_1(target):
    result = await target.helm.install(target.release, CHART, target.namespace)

    status = await target.helm.status(target.release, target.namespace)

    assert (result.ok, result.message) == (True, "")
    assert (status.status, status.revision) == (HelmReleaseStatus.DEPLOYED, 1)
    assert f"name: {target.release}" in result.manifest
    assert status.manifest == result.manifest


async def test_a_release_is_not_found_in_another_namespace(target):
    if target.other_namespace is None:
        pytest.skip("The run on a cluster has one namespace only.")
    await target.helm.install(target.release, CHART, target.namespace)

    assert await target.helm.status(target.release, target.other_namespace) is None


async def test_a_release_name_that_is_in_use_is_free_in_another_namespace(target):
    if target.other_namespace is None:
        pytest.skip("The run on a cluster has one namespace only.")
    await target.helm.install(target.release, CHART, target.namespace)

    assert (await target.helm.install(target.release, CHART, target.other_namespace)).ok


async def test_an_install_under_a_release_name_that_is_in_use_is_refused(target):
    await target.helm.install(target.release, CHART, target.namespace)

    result = await target.helm.install(target.release, CHART, target.namespace)

    assert not result.ok
    assert "cannot reuse a name" in result.message
    assert result.reason is HelmFailureReason.NAME_IN_USE
    assert result.manifest is None
    assert (await target.helm.status(target.release, target.namespace)).revision == 1


async def test_an_upgrade_raises_the_revision(target):
    await target.helm.install(target.release, CHART, target.namespace)

    result = await target.helm.upgrade(target.release, CHART, target.namespace)

    status = await target.helm.status(target.release, target.namespace)

    assert result.ok
    assert f"name: {target.release}" in result.manifest
    assert (status.status, status.revision) == (HelmReleaseStatus.DEPLOYED, 2)


async def test_an_upgrade_of_a_release_that_does_not_exist_is_refused(target):
    result = await target.helm.upgrade(target.release, CHART, target.namespace)

    assert not result.ok
    assert "has no deployed releases" in result.message
    assert result.reason is HelmFailureReason.NOT_DEPLOYED
    assert await target.helm.status(target.release, target.namespace) is None


async def test_a_dry_run_returns_a_manifest_and_installs_nothing(target):
    result = await target.helm.dry_run(target.release, CHART, target.namespace)

    assert result.ok
    assert f"name: {target.release}" in result.manifest
    assert await target.helm.status(target.release, target.namespace) is None


async def test_a_dry_run_accepts_a_release_name_that_is_in_use(target):
    await target.helm.install(target.release, CHART, target.namespace)

    result = await target.helm.dry_run(target.release, CHART, target.namespace)

    assert result.ok
    assert (await target.helm.status(target.release, target.namespace)).revision == 1


async def test_uninstall_removes_the_release(target):
    await target.helm.install(target.release, CHART, target.namespace)

    result = await target.helm.uninstall(target.release, target.namespace)

    assert result == HelmResult(ok=True, message="")
    assert await target.helm.status(target.release, target.namespace) is None


async def test_uninstall_of_a_release_that_does_not_exist_is_not_a_failure(target):
    assert await target.helm.uninstall(target.release, target.namespace) == HelmResult(ok=True, message="")
