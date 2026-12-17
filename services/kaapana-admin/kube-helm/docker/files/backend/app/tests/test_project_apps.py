"""/uninstall-project-apps: which releases count as a project's apps, and that the call
only succeeds once they are gone. Runs without a cluster; helm is mocked."""

import json
import os
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

for key, value in {
    "SECRET_KEY": "x",
    "APPLICATION_ROOT": "/",
    "HELM_EXTENSIONS_CACHE": "/tmp",
    "HELM_PLATFORMS_CACHE": "/tmp",
    "KAAPANA_COLLECTIONS": "x",
    "HELM_NAMESPACE": "admin",
    "RELEASE_NAME": "x",
    "REGISTRY_URL": "x",
    "KUBECTL_PATH": "kubectl",
    "HELM_PATH": "helm",
    "CONTAINERD_SOCK": "x",
}.items():
    os.environ.setdefault(key, value)

# Present in the image, not in a plain test environment.
for name in (
    "kaapanapy",
    "kaapanapy.logger",
    "distutils",
    "distutils.version",
    "aiofiles",
    "aiofiles.os",
):
    sys.modules.setdefault(name, MagicMock())

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import routes, utils  # noqa: E402

PROJECT_ID = "1234abcd-0000-4000-8000-000000000000"
NAMESPACE = "kaapana-project-1234abcd"
LABEL = f"kaapana.ai/project-id={PROJECT_ID}"


def install_command(release_name, sets=None, **params):
    """The helm command kube-helm builds to start a chart with these extension
    parameters, and with `sets`, which is what a workflow passes."""
    with (
        patch.object(utils.helm_helper, "helm_get_values", return_value={}),
        patch.object(utils.helm_helper, "helm_show_values", return_value={}),
        patch.object(utils, "get_helm_status_name", return_value=""),
    ):
        return utils.build_helm_install_preflight(
            {
                "name": "chart",
                "version": "1",
                "release_name": release_name,
                "keywords": ["kaapanamultiinstallable"],
                "extension_params": params,
                **({"sets": sets} if sets else {}),
            }
        )["helm_command"]


def test_an_app_started_in_a_project_is_labelled():
    command = install_command(
        "minio-sync-1234abcd", project_id=PROJECT_ID, project_namespace=NAMESPACE
    )
    assert f"--labels '{LABEL}'" in command
    assert "kaapana.ai/kaapanamultiinstallable=True" in command


@pytest.mark.parametrize(
    "release_name, params",
    [
        ("extension", {}),
        ("app", {"project_id": None}),
        (NAMESPACE, {"project_id": PROJECT_ID, "project_namespace": NAMESPACE}),
        ("login", {"project_id": PROJECT_ID, "secret_scope": "Service-Secret"}),
    ],
)
def test_other_releases_are_not_labelled(release_name, params):
    assert "kaapana.ai/project-id" not in install_command(release_name, **params)


def test_an_app_a_workflow_started_is_not_labelled():
    command = install_command("flow", sets={"global.project_id": PROJECT_ID})
    assert PROJECT_ID in command and LABEL not in command


def test_a_projects_own_registry_login_is_labelled():
    command = install_command(
        "login", project_id=PROJECT_ID, secret_scope="Project-Secret"
    )
    assert LABEL in command


def uninstall(releases, answers=None, ls_ok=True):
    """Call the endpoint with `releases` installed; `answers` holds the helm result of
    an uninstall by release name. Returns the response and the uninstall commands."""
    commands = []

    def helm(command, **_):
        if " ls " in command:
            assert f"--selector {LABEL} " in command
            return ls_ok, json.dumps([{"name": r} for r in releases])
        commands.append(command)
        return (answers or {}).get(command.split()[-1], (True, "uninstalled"))

    app = FastAPI()
    app.include_router(routes.router)
    with patch.object(utils.helm_helper, "execute_shell_command", side_effect=helm):
        response = TestClient(app).post(
            "/uninstall-project-apps", json={"project_id": PROJECT_ID}
        )
    return response, commands


def test_waits_until_the_pods_of_every_app_are_gone():
    response, commands = uninstall(["sync", "jupyter"])
    assert response.status_code == 200
    assert response.json() == ["sync", "jupyter"]
    assert sorted(c.split()[-1] for c in commands) == ["jupyter", "sync"]
    assert all("--wait" in c and "--cascade foreground" in c for c in commands)


def test_a_project_without_apps_is_fine():
    response, commands = uninstall([])
    assert (response.status_code, response.json(), commands) == (200, [], [])


def test_an_app_that_stays_is_an_error_but_the_others_are_uninstalled():
    response, commands = uninstall(["a", "b"], {"a": (False, "timed out")})
    assert response.status_code == 500
    assert "'a': 'timed out'" in response.json()["detail"]
    assert len(commands) == 2


def test_an_app_that_is_gone_already_is_fine():
    gone = "Error: uninstall: Release not loaded: a: release: not found"
    response, _ = uninstall(["a"], {"a": (False, gone)})
    assert response.status_code == 200


def test_an_app_that_timed_out_counts_as_left_even_if_its_record_is_gone():
    answer = (
        "Error: uninstallation completed with 2 error(s): timed out waiting for the"
        " condition; uninstall: Failed to purge the release: release: not found"
    )
    response, _ = uninstall(["a"], {"a": (False, answer)})
    assert response.status_code == 500


def test_a_failed_listing_is_an_error():
    response, commands = uninstall(["a"], ls_ok=False)
    assert (response.status_code, commands) == (500, [])


def test_only_a_project_id_is_accepted():
    app = FastAPI()
    app.include_router(routes.router)
    with patch.object(utils, "uninstall_project_apps") as uninstall_apps:
        response = TestClient(app).post(
            "/uninstall-project-apps", json={"project_id": "x; reboot"}
        )
    assert response.status_code == 422
    uninstall_apps.assert_not_called()


def test_the_apps_are_listed_only_after_a_running_auto_launch_cycle():
    # The cycle may be installing an app of the project right now (#2264).
    listed = threading.Event()

    def helm(command, **_):
        listed.set()
        return True, "[]"

    with patch.object(utils.helm_helper, "execute_shell_command", side_effect=helm):
        with utils.project_apps_lock:
            call = threading.Thread(
                target=utils.uninstall_project_apps, args=(PROJECT_ID,)
            )
            call.start()
            assert not listed.wait(0.5)
        call.join(5)
    assert listed.is_set()
