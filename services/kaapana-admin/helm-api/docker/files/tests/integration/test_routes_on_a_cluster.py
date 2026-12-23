"""This test uses the routes for charts and releases with the real helm on a real cluster.

The other tests of the routes use a fake helm. Only this test notices when the service passes a file or a value
that the real helm does not accept.

It needs a kubeconfig and a namespace in which the caller may create objects. The environment variable
HELM_API_TEST_NAMESPACE names it.
"""

import os
import shutil
import subprocess
from dataclasses import replace
from uuid import uuid4

import pytest
from app.helm import Helm, HelmReleaseStatus

from tests.fake_aii import PROJECT
from tests.helpers import TRICKY_VALUE, pack_folder, register

NAMESPACE = os.environ.get("HELM_API_TEST_NAMESPACE")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("helm") is None, reason="The helm binary is not installed."),
    pytest.mark.skipif(not NAMESPACE, reason="HELM_API_TEST_NAMESPACE is not set."),
]

helm = Helm()


async def test_a_registered_chart_is_installed_with_the_parameters_of_the_request_and_uninstalled(client, aii):
    project_id = uuid4()
    aii.projects[project_id] = replace(PROJECT, namespace=NAMESPACE)
    registration = await register(client, pack_folder())
    assert registration.status_code == 201, registration.text

    response = await client.post(
        "/v1/releases",
        json={
            "chart_id": "jupyterlab",
            "name": "my-notebook",
            "project_id": str(project_id),
            "parameters": {"dataFolder": TRICKY_VALUE, "memory": 16},
        },
    )

    assert response.status_code == 201, response.text
    release = response.json()["helm_release_name"]
    release_url = f"/v1/releases/{response.json()['id']}"
    try:
        assert (await helm.status(release, NAMESPACE)).status is HelmReleaseStatus.DEPLOYED
        manifest = subprocess.check_output(["helm", "get", "manifest", release, "--namespace", NAMESPACE], text=True)
        assert f'projectFolder: "{TRICKY_VALUE}"' in manifest
        assert 'memory: "16Gi"' in manifest
        assert (await client.get(f"{release_url}/status")).json() == {"status": "deployed"}

        uninstall = await client.delete(release_url)

        assert uninstall.status_code == 204, uninstall.text
        assert await helm.status(release, NAMESPACE) is None
        assert (await client.get(release_url)).status_code == 404
        assert (await client.get(f"{release_url}/status")).status_code == 404
    finally:
        await helm.uninstall(release, NAMESPACE)
