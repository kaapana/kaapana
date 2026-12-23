"""/delete-namespace: which namespaces kube-helm refuses, and how Kubernetes answers
map to HTTP status codes. Runs without a cluster; CoreV1Api is mocked."""

import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kubernetes.client.rest import ApiException

from app import utils

NAMESPACE = "kaapana-project-1234abcd"


@pytest.fixture(autouse=True)
def platform_prefix():
    with patch.object(utils.settings, "platform_prefix", "kaapana"):
        yield


@pytest.fixture
def core_v1():
    api = MagicMock()
    with (
        patch.object(utils, "ensure_k8s_config"),
        patch.object(utils.client, "CoreV1Api", return_value=api),
    ):
        yield api


@pytest.fixture
def http(core_v1):
    sys.modules.setdefault("aiofiles", MagicMock())
    sys.modules.setdefault("aiofiles.os", MagicMock())
    from app import routes

    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def test_deletes_without_waiting(core_v1):
    assert "Started deleting" in utils.delete_namespace(NAMESPACE)
    core_v1.delete_namespace.assert_called_once_with(NAMESPACE)


def test_missing_namespace_counts_as_deleted(core_v1):
    core_v1.delete_namespace.side_effect = ApiException(status=404)
    assert "already gone" in utils.delete_namespace(NAMESPACE)


def test_namespace_being_deleted_counts_as_deleted(core_v1):
    core_v1.delete_namespace.side_effect = ApiException(status=409)
    assert "already being deleted" in utils.delete_namespace(NAMESPACE)


def test_refuses_everything_without_a_platform_prefix(core_v1):
    with patch.object(utils.settings, "platform_prefix", None):
        with pytest.raises(utils.NamespaceDeleteRefused):
            utils.delete_namespace(NAMESPACE)
    core_v1.delete_namespace.assert_not_called()


def test_forbidden_is_its_own_error(core_v1):
    core_v1.delete_namespace.side_effect = ApiException(status=403)
    with pytest.raises(utils.NamespaceDeleteForbidden):
        utils.delete_namespace(NAMESPACE)


def test_other_api_errors_are_raised(core_v1):
    core_v1.delete_namespace.side_effect = ApiException(status=500)
    with pytest.raises(ApiException):
        utils.delete_namespace(NAMESPACE)


@pytest.mark.parametrize(
    "namespace",
    [
        # Platform namespaces: only project namespaces may be deleted.
        "admin",
        "services",
        "extensions",
        "kaapana-system",
        "gpu-operator-resources",
        "default",
        "kube-system",
        "kube-public",
        # The admin project's namespace is the platform's default project namespace.
        "kaapana-project-admin",
        # Not a project namespace of this platform.
        "kaapana-project-",
        "other-project-1234abcd",
        "kaapana-projects-1234abcd",
        "",
        None,
        3,
    ],
)
def test_refuses_everything_but_project_namespaces(core_v1, namespace):
    with pytest.raises(utils.NamespaceDeleteRefused):
        utils.delete_namespace(namespace)
    core_v1.delete_namespace.assert_not_called()


@pytest.mark.parametrize(
    "side_effect, status",
    [
        (None, 200),
        (ApiException(status=404), 200),
        (ApiException(status=409), 200),
        (ApiException(status=403), 403),
        (ApiException(status=500), 500),
    ],
)
def test_route_status_codes(http, core_v1, side_effect, status):
    core_v1.delete_namespace.side_effect = side_effect
    response = http.post("/delete-namespace", json={"namespace": NAMESPACE})
    assert response.status_code == status


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"namespace": "admin"},
        {"namespace": "services"},
        {"namespace": "kaapana-project-admin"},
    ],
)
def test_route_rejects_bad_requests(http, core_v1, payload):
    response = http.post("/delete-namespace", json=payload)
    assert response.status_code == 400
    core_v1.delete_namespace.assert_not_called()
