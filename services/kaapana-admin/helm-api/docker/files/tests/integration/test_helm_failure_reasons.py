"""These tests check that the helm module recognises why the real helm refuses a call.

Helm reports every refusal with the same exit code, so the module reads the reason from the error text. A new
version of helm can word an error differently. These tests then fail, and the patterns of the module need an
update.

The tests need the helm binary, a kubeconfig and a namespace in which they may create objects. The environment
variable HELM_API_TEST_NAMESPACE names this namespace. The account also needs the right to act as another user
and to create quotas, jobs and pods in the namespace.
"""

import asyncio
import os
import shutil
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from app.helm import Helm, HelmFailureReason

from tests.helpers import CHART

NAMESPACE = os.environ.get("HELM_API_TEST_NAMESPACE")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("helm") is None, reason="The helm binary is not installed."),
    pytest.mark.skipif(not NAMESPACE, reason="HELM_API_TEST_NAMESPACE is not set."),
]

helm = Helm()

SCHEMA = '{"type": "object", "properties": {"data": {"type": "object", "properties": {"projectFolder": {"type": "string"}}}}}'

CONFIG_MAP = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: {name}
"""

QUOTA_WITHOUT_PODS = """\
apiVersion: v1
kind: ResourceQuota
metadata:
  name: {{ .Release.Name }}
spec:
  hard:
    pods: "0"
"""

POD = """\
apiVersion: v1
kind: Pod
metadata:
  name: {{ .Release.Name }}
spec:
  containers:
    - name: none
      image: invalid.invalid/none:1
"""

# The job is suspended, so it starts no pod and never finishes. Helm waits for it until its own time limit and
# then deletes it.
HOOK_THAT_NEVER_FINISHES = """\
apiVersion: batch/v1
kind: Job
metadata:
  name: {{ .Release.Name }}-hook
  annotations:
    "helm.sh/hook": pre-install
    "helm.sh/hook-delete-policy": before-hook-creation,hook-succeeded,hook-failed
spec:
  suspend: true
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: none
          image: invalid.invalid/none:1
"""

INVALID_LABEL = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .Release.Name }}
  labels:
    name: "<not a label>"
"""

TEXT_AS_PORT = """\
apiVersion: v1
kind: Service
metadata:
  name: {{ .Release.Name }}
spec:
  ports:
    - port: "http"
"""

INVALID_MEMORY_SIZE = (
    POD
    + """\
      resources:
        limits:
          memory: "1 Gi"
"""
)

TEMPLATE_THAT_FAILS = '{{ fail "The chart refuses to render." }}\n'


def write_chart(folder: Path, template: str) -> Path:
    (folder / "templates").mkdir(parents=True)
    (folder / "Chart.yaml").write_text(f"apiVersion: v2\nname: {folder.name}\nversion: 0.1.0\n")
    (folder / "templates" / "object.yaml").write_text(template)
    return folder


@pytest_asyncio.fixture
async def release():
    """Each test gets its own release name. A release left behind by an earlier run then cannot disturb it."""
    name = f"helm-api-test-{uuid.uuid4().hex[:8]}"
    yield name
    await helm.uninstall(name, NAMESPACE)


@pytest_asyncio.fixture
async def other_release():
    name = f"helm-api-test-{uuid.uuid4().hex[:8]}"
    yield name
    await helm.uninstall(name, NAMESPACE)


async def test_an_install_under_a_release_name_that_is_in_use(release):
    await helm.install(release, CHART, NAMESPACE)

    result = await helm.install(release, CHART, NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.NAME_IN_USE


async def test_an_upgrade_of_a_release_that_does_not_exist(release):
    result = await helm.upgrade(release, CHART, NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.NOT_DEPLOYED


async def test_an_upgrade_while_the_install_of_the_release_is_running(release, tmp_path):
    chart = write_chart(tmp_path / "hook", HOOK_THAT_NEVER_FINISHES)
    install = asyncio.create_task(helm.install(release, chart, NAMESPACE, timeout_s=3))
    while not install.done() and await helm.status(release, NAMESPACE) is None:
        await asyncio.sleep(0.1)

    result = await helm.upgrade(release, CHART, NAMESPACE)

    await install
    assert not result.ok
    assert result.reason is HelmFailureReason.OPERATION_IN_PROGRESS


async def test_a_cluster_that_cannot_be_reached(release, monkeypatch):
    monkeypatch.setenv("HELM_KUBEAPISERVER", "https://127.0.0.1:1")

    result = await helm.install(release, CHART, NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.CLUSTER_UNREACHABLE


async def test_an_install_into_a_namespace_that_does_not_exist(release):
    result = await helm.install(release, CHART, f"helm-api-test-{uuid.uuid4().hex[:8]}")

    assert not result.ok
    assert result.reason is HelmFailureReason.NAMESPACE_NOT_FOUND


async def test_an_install_by_an_account_without_rights(release, monkeypatch):
    monkeypatch.setenv("HELM_KUBEASUSER", "helm-api-test-account-without-rights")

    result = await helm.install(release, CHART, NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.NO_PERMISSION


async def test_an_install_that_exceeds_the_quota_of_the_namespace(release, other_release, tmp_path):
    await helm.install(release, write_chart(tmp_path / "quota", QUOTA_WITHOUT_PODS), NAMESPACE)

    result = await helm.install(other_release, write_chart(tmp_path / "pod", POD), NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.QUOTA_EXCEEDED


async def test_an_install_of_an_object_that_belongs_to_another_release(release, other_release, tmp_path):
    chart = write_chart(tmp_path / "shared", CONFIG_MAP.format(name=f"{release}-shared"))
    await helm.install(release, chart, NAMESPACE)

    result = await helm.install(other_release, chart, NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.OBJECT_EXISTS


async def test_an_install_with_values_that_the_schema_of_the_chart_rejects(release, tmp_path):
    chart = shutil.copytree(CHART, tmp_path / "chart")
    (chart / "values.schema.json").write_text(SCHEMA)
    values_file = tmp_path / "values.yaml"
    values_file.write_text("data:\n  projectFolder: 5\n")

    result = await helm.install(release, chart, NAMESPACE, values_file=values_file)

    assert not result.ok
    assert result.reason is HelmFailureReason.INVALID_VALUES


@pytest.mark.parametrize("template", [INVALID_LABEL, TEXT_AS_PORT, INVALID_MEMORY_SIZE])
async def test_an_install_of_an_object_that_the_cluster_does_not_accept(release, tmp_path, template):
    result = await helm.install(release, write_chart(tmp_path / "invalid", template), NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.INVALID_OBJECT


async def test_an_install_that_runs_into_the_time_limit_of_helm(release, tmp_path):
    chart = write_chart(tmp_path / "hook", HOOK_THAT_NEVER_FINISHES)

    result = await helm.install(release, chart, NAMESPACE, timeout_s=1)

    assert not result.ok
    assert result.reason is HelmFailureReason.TIMED_OUT


async def test_a_refusal_that_the_module_does_not_recognise(release, tmp_path):
    result = await helm.install(release, write_chart(tmp_path / "broken", TEMPLATE_THAT_FAILS), NAMESPACE)

    assert not result.ok
    assert result.reason is HelmFailureReason.UNKNOWN
