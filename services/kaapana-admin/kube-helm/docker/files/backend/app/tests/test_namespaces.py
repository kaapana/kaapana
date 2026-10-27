"""Creates or checks project namespaces against a fake Kubernetes API."""

import pytest
from kubernetes.client.rest import ApiException


class FakeCoreV1Api:
    """Records the calls and answers them with the given HTTP status, None means success."""

    def __init__(self, create_status=None, check_status=None):
        self.create_status = create_status
        self.check_status = check_status
        self.created = []
        self.checks = []

    def create_namespace(self, body):
        self.created.append(body.metadata.name)
        if self.create_status:
            raise ApiException(status=self.create_status)

    def create_namespaced_config_map(self, namespace, body, dry_run=None):
        self.checks.append((namespace, dry_run))
        if self.check_status:
            raise ApiException(status=self.check_status)


@pytest.fixture
def kube(monkeypatch):
    """Returns a function that installs a FakeCoreV1Api with the given answers."""
    from app import utils

    monkeypatch.setattr(utils, "ensure_k8s_config", lambda: None)

    def install(**statuses):
        api = FakeCoreV1Api(**statuses)
        monkeypatch.setattr(utils.client, "CoreV1Api", lambda: api)
        return api

    return install


def test_creates_a_missing_namespace(kube):
    from app import utils

    api = kube()
    utils.create_namespace_if_not_exists("project-abcd1234")
    assert api.created == ["project-abcd1234"]
    assert api.checks == []


def test_accepts_an_existing_namespace(kube):
    from app import utils

    api = kube(create_status=409)
    utils.create_namespace_if_not_exists("project-abcd1234")
    assert api.checks == []


def test_uses_a_prepared_namespace_without_the_right_to_create_one(kube):
    from app import utils

    api = kube(create_status=403)
    utils.create_namespace_if_not_exists("project-abcd1234")
    assert api.checks == [("project-abcd1234", "All")]


@pytest.mark.parametrize("check_status", [404, 403])
def test_reports_a_namespace_that_cannot_be_used(kube, check_status):
    from app import utils

    kube(create_status=403, check_status=check_status)
    with pytest.raises(utils.NamespaceUnavailableError) as error:
        utils.create_namespace_if_not_exists("project-abcd1234")
    assert error.value.status_code == check_status
    assert "project-abcd1234" in str(error.value)


@pytest.mark.parametrize("create_status, check_status", [(500, None), (403, 500)])
def test_passes_other_api_errors_on(kube, create_status, check_status):
    from app import utils

    kube(create_status=create_status, check_status=check_status)
    with pytest.raises(ApiException) as error:
        utils.create_namespace_if_not_exists("project-abcd1234")
    assert error.value.status == 500


def test_route_confirms_an_available_namespace(client):
    response = client.post("/create-namespace", json={"namespace": "project-abcd1234"})
    assert response.status_code == 200


def test_route_answers_with_the_status_of_the_namespace_check(client, monkeypatch):
    from app import utils

    def unavailable(namespace):
        raise utils.NamespaceUnavailableError(f"Namespace '{namespace}' does not exist", 404)

    monkeypatch.setattr(utils, "create_namespace_if_not_exists", unavailable)
    response = client.post("/create-namespace", json={"namespace": "project-abcd1234"})
    assert response.status_code == 404
    assert "project-abcd1234" in response.text


def test_route_requires_a_namespace(client):
    response = client.post("/create-namespace", json={})
    assert response.status_code == 400
