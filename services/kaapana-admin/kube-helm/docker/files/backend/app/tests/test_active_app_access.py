"""Who sees and may end which active application, and which Helm values leave kube-helm.

Runs offline: the rules against app.auth_utils, the route wiring with conftest's client.
"""

import base64
import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.auth_utils import (
    caller_project_ids,
    may_complete_app,
    may_see_app,
    public_values,
)

PROJECT_A = "11111111-1111-1111-1111-111111111111"
PROJECT_B = "22222222-2222-2222-2222-222222222222"


def _token(payload: dict) -> str:
    def part(data: dict) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        return raw.rstrip("=")

    return f"{part({'alg': 'none'})}.{part(payload)}.signature"


def _request(payload=None) -> Request:
    headers = []
    if payload is not None:
        headers.append((b"x-forwarded-access-token", _token(payload).encode()))
    return Request({"type": "http", "headers": headers})


def _member_of(*project_ids) -> Request:
    return _request(
        {
            "realm_access": {"roles": ["user"]},
            "projects": [{"id": pid, "name": f"p-{pid[:4]}"} for pid in project_ids],
        }
    )


def _app(project: str, from_workflow_run: bool) -> dict:
    return {"project": project, "from_workflow_run": from_workflow_run}


ADMIN_REQUESTS = [
    pytest.param(_request({"realm_access": {"roles": ["admin"]}}), id="realm-role"),
    pytest.param(
        _request({"realm_access": {"roles": []}, "groups": ["/kaapana_admin"]}),
        id="group",
    ),
]


@pytest.mark.parametrize("project", [PROJECT_A, PROJECT_B, ""])
def test_caller_without_token_sees_every_app(project):
    assert may_see_app(_request(), project)


@pytest.mark.parametrize("admin", ADMIN_REQUESTS)
@pytest.mark.parametrize("project", [PROJECT_A, PROJECT_B, ""])
def test_admin_sees_every_app(admin, project):
    assert may_see_app(admin, project)


def test_member_sees_only_own_project_apps():
    member = _member_of(PROJECT_A)
    assert may_see_app(member, PROJECT_A)
    assert not may_see_app(member, PROJECT_B)
    assert not may_see_app(member, "")
    assert not may_see_app(member, None)


@pytest.mark.parametrize(
    "claim",
    [
        pytest.param(None, id="null"),
        pytest.param(PROJECT_A, id="string"),
        pytest.param({"id": PROJECT_A}, id="dict"),
        pytest.param([{"name": "a"}, PROJECT_A, None, {"id": 5}], id="no-ids"),
    ],
)
def test_malformed_projects_claim_sees_nothing(claim):
    request = _request({"realm_access": {"roles": ["user"]}, "projects": claim})
    assert caller_project_ids(request) == set()
    assert not may_see_app(request, PROJECT_A)
    assert not may_see_app(request, "")


def test_missing_projects_claim_sees_nothing():
    request = _request({"realm_access": {"roles": ["user"]}})
    assert caller_project_ids(request) == set()
    assert not may_see_app(request, PROJECT_A)


def test_undecodable_token_sees_nothing():
    request = Request({"type": "http", "headers": [(b"x-forwarded-access-token", b"not-a-jwt")]})
    assert not may_see_app(request, PROJECT_A)
    assert not may_see_app(request, "")


def test_empty_token_header_sees_nothing():
    request = Request({"type": "http", "headers": [(b"x-forwarded-access-token", b"")]})
    assert not may_see_app(request, PROJECT_A)
    assert not may_see_app(request, "")
    assert not may_complete_app(request, _app("", True))


def test_project_header_grants_nothing():
    request = _member_of(PROJECT_A)
    request.scope["headers"].append((b"project", json.dumps({"id": PROJECT_B, "name": "b"}).encode()))
    assert not may_see_app(request, PROJECT_B)
    assert not may_complete_app(request, _app(PROJECT_B, True))


def test_public_values_keep_only_extension_params():
    values = {
        "global": {"credentials_minio_password": "x", "oidc_client_secret": "y"},
        "extension_params": {"mode": "fast"},
        "image": "app",
    }
    assert public_values(values) == {"extension_params": {"mode": "fast"}}


@pytest.mark.parametrize("values", [{}, None, {"global": {"a": "b"}}, ["x"]])
def test_public_values_without_extension_params_are_empty(values):
    assert public_values(values) == {}


def test_member_may_complete_own_workflow_app():
    assert may_complete_app(_member_of(PROJECT_A), _app(PROJECT_A, True))


def test_member_may_not_complete_installed_app():
    assert not may_complete_app(_member_of(PROJECT_A), _app(PROJECT_A, False))


def test_member_may_not_complete_other_project_app():
    member = _member_of(PROJECT_A)
    assert not may_complete_app(member, _app(PROJECT_B, True))
    assert not may_complete_app(member, _app("", True))


@pytest.mark.parametrize("admin", ADMIN_REQUESTS)
def test_admin_may_complete_any_app(admin):
    assert may_complete_app(admin, _app(PROJECT_B, False))
    assert may_complete_app(admin, _app("", False))


def test_caller_without_token_may_complete_any_app():
    assert may_complete_app(_request(), _app("", False))


def _ingress_app(project: str, from_workflow_run: bool, release_name: str) -> dict:
    return {
        "name": release_name,
        "namespace": "project-ns",
        "created_at": "2026-01-01T00:00:00Z",
        "project": project,
        "paths": ["/app"],
        "annotations": {},
        "release_name": release_name,
        "from_workflow_run": from_workflow_run,
    }


@pytest.fixture
def ingresses(monkeypatch):
    from app import helm_helper, routes

    apps = [_ingress_app(PROJECT_A, False, "app-a"), _ingress_app(PROJECT_B, True, "app-b")]
    monkeypatch.setattr(routes.utils, "get_active_apps_from_ingresses", lambda filters: [dict(a) for a in apps])
    no_pods = SimpleNamespace(name=[], ready=[], status=[], restarts=[], age=[])
    monkeypatch.setattr(helm_helper, "get_kube_objects", lambda release_name: (None, True, None, no_pods))
    monkeypatch.setattr(
        helm_helper,
        "helm_get_values",
        lambda release_name: {"extension_params": {"x": 1}, "global": {"credentials": "secret"}},
    )


def _member_headers(*project_ids) -> dict:
    token = _token({"realm_access": {"roles": ["user"]}, "projects": [{"id": pid} for pid in project_ids]})
    return {"x-forwarded-access-token": token}


def test_route_lists_only_own_project_apps_without_global_values(client, ingresses):
    response = client.get("/active-applications", headers=_member_headers(PROJECT_A))

    assert response.status_code == 200
    assert [(app["release_name"], app["values"]) for app in response.json()] == [
        ("app-a", {"extension_params": {"x": 1}})
    ]


def test_route_refuses_to_end_another_projects_app(client, fake_cli, ingresses):
    response = client.post(
        "/complete-active-application", headers=_member_headers(PROJECT_A), json={"release_name": "app-b"}
    )

    assert response.status_code == 403
    assert fake_cli.calls_with("uninstall") == []
