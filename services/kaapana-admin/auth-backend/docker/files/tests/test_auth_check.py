"""Seam tests for auth_check, the traefik forwardAuth endpoint.

The AII fetch and OPA call are monkeypatched so no live services are needed;
what is under test is how auth_check wires them together: prefix stripping,
project enrichment, the trusted Project response header, and the security
guards (shape validation, deny-safe fetch failures, auth gating).
"""

import asyncio
import json

import httpx
import jwt
import main
import pytest
from fastapi.testclient import TestClient

PROJECT = {"id": "11111111-2222-3333-4444-555555555555", "short_id": "11111111"}
# Member token: carries PROJECT in its `projects` claim (the AII-sourced shape).
TOKEN = jwt.encode(
    {"sub": "user", "projects": [{"id": PROJECT["id"], "name": "p"}]},
    "secret",
    algorithm="HS256",
)
# Non-member: authenticated, but no matching project membership.
NON_MEMBER_TOKEN = jwt.encode(
    {"sub": "user", "projects": [{"id": "99999999-0000-0000-0000-000000000000"}]},
    "secret",
    algorithm="HS256",
)
ADMIN_TOKEN = jwt.encode(
    {"sub": "admin", "projects": [], "realm_access": {"roles": ["admin"]}},
    "secret",
    algorithm="HS256",
)

client = TestClient(main.app)


@pytest.fixture
def opa_recorder(monkeypatch):
    """Capture the OPA input; default the decision to allow (200)."""
    captured = {}

    async def fake_check_endpoint(input):
        captured["input"] = input["input"]
        return captured.get("decision", True)

    monkeypatch.setattr(main, "check_endpoint", fake_check_endpoint)
    return captured


def _auth_check(uri, *, token=TOKEN, extra_headers=None):
    headers = {"x-forwarded-uri": uri, "x-forwarded-method": "GET"}
    if token is not None:
        headers["x-forwarded-access-token"] = token
    headers.update(extra_headers or {})
    return client.get("/auth-check", headers=headers)


@pytest.mark.parametrize(
    "uri, expected_prefix",
    [
        ("/project/11111111/data-gallery-ui?limit=10", "/data-gallery-ui?limit=10"),
        ("/project/11111111/data-api/v1/ws/events", "/data-api/v1/ws/events"),
        ("/project/11111111/storage-api/v1/entities/abc/upload", "/storage-api/v1/entities/abc/upload"),
        ("/project/11111111/dicomweb-api/studies?PatientID=x", "/dicomweb-api/studies?PatientID=x"),
    ],
)
def test_resolved_project_strips_prefix_and_sets_header(monkeypatch, opa_recorder, uri, expected_prefix):
    async def fake_fetch(identifier):
        assert identifier == "11111111"
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check(uri)

    assert resp.status_code == 200
    assert opa_recorder["input"]["requested_prefix"] == expected_prefix
    assert opa_recorder["input"]["project"] == PROJECT
    # (c) Project header present only when a project was resolved.
    assert json.loads(resp.headers["Project"]) == PROJECT


def _aii_answers(monkeypatch, answer):
    """AII's answer to the real fetch_project: an httpx.Response, or an exception to raise."""

    async def fake_get(url, timeout=None):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(main.client, "get", fake_get)


UNRESOLVED = pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, json={"detail": "Project not found"}),
        httpx.Response(503),
        httpx.ReadTimeout("aii timed out"),
        httpx.ConnectError("aii down"),
    ],
    ids=["unknown-id", "aii-5xx", "aii-timeout", "aii-down"],
)


@UNRESOLVED
@pytest.mark.parametrize(
    "uri",
    [
        "/project/deadbeef/data-gallery-ui",
        "/project/deadbeef/data-api/v1/entities/query",
        "/project/deadbeef/data-api/v1/ws/events",
        "/project/deadbeef/storage-api/v1/download",
        "/project/deadbeef/dicomweb-api/studies",
    ],
)
def test_service_path_under_unresolved_project_is_denied(monkeypatch, opa_recorder, answer, uri):
    # An admin, whom OPA allows everything: without the Project header data-api would serve all projects.
    _aii_answers(monkeypatch, answer)

    resp = _auth_check(uri, token=ADMIN_TOKEN)

    assert resp.status_code == 403
    assert "Project" not in resp.headers
    assert "input" not in opa_recorder


@UNRESOLVED
@pytest.mark.parametrize("uri", ["/project/stale", "/project/stale/", "/project/stale?x=1"])
@pytest.mark.parametrize("decision", [True, False])
def test_bare_document_of_unresolved_project_is_left_to_opa(monkeypatch, opa_recorder, answer, uri, decision):
    _aii_answers(monkeypatch, answer)
    opa_recorder["decision"] = decision

    resp = _auth_check(uri, token=ADMIN_TOKEN)

    assert resp.status_code == (200 if decision else 403)
    assert opa_recorder["input"]["requested_prefix"] == uri
    assert "project" not in opa_recorder["input"]
    assert "Project" not in resp.headers


def test_aii_list_response_is_not_treated_as_project(monkeypatch, opa_recorder):
    # (d) /projects/rights returns a JSON list; the real fetch_project must
    # reject it so no array reaches the trusted Project header.
    class FakeResponse:
        is_success = True

        def json(self):
            return [{"id": 1, "name": "read"}]

    async def fake_get(url, timeout=None):
        return FakeResponse()

    monkeypatch.setattr(main.client, "get", fake_get)

    resp = _auth_check("/project/rights/x")

    assert resp.status_code == 403
    assert "Project" not in resp.headers


def test_unauthenticated_request_is_not_enriched(monkeypatch, opa_recorder):
    # (e) no token -> enrichment must not run at all (no AII probe, no header).
    called = False

    async def fake_fetch(identifier):
        nonlocal called
        called = True
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check("/project/11111111/data-gallery-ui", token=None)

    assert resp.status_code == 403
    assert called is False
    assert "Project" not in resp.headers


# --- gateway membership enforcement (finding-3 fix) ---


@pytest.mark.parametrize(
    "uri",
    [
        "/project/11111111/data-gallery-ui",
        "/project/11111111/data-api/v1/ws/events",
        "/project/11111111/storage-api/v1/download",
        "/project/11111111/dicomweb-api/studies",
    ],
)
def test_non_member_scoped_service_request_is_denied(monkeypatch, opa_recorder, uri):
    # Non-admin who is not a member of the resolved project: 403 before OPA,
    # and crucially no Project header leaked in the response.
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check(uri, token=NON_MEMBER_TOKEN)

    assert resp.status_code == 403
    assert "Project" not in resp.headers
    # Denied before OPA -> the policy was never consulted.
    assert "input" not in opa_recorder


def test_member_scoped_service_request_is_allowed(monkeypatch, opa_recorder):
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check("/project/11111111/data-gallery-ui", token=TOKEN)

    assert resp.status_code == 200
    assert opa_recorder["input"]["project"] == PROJECT
    assert json.loads(resp.headers["Project"]) == PROJECT


def test_admin_scoped_to_foreign_project_is_allowed(monkeypatch, opa_recorder):
    # Admin has no membership of PROJECT (empty projects claim) but may scope
    # anywhere; downstream services still apply their own read/write rules.
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check("/project/11111111/data-gallery-ui", token=ADMIN_TOKEN)

    assert resp.status_code == 200
    assert opa_recorder["input"]["project"] == PROJECT
    assert json.loads(resp.headers["Project"]) == PROJECT


@pytest.mark.parametrize(
    "uri, expected_prefix",
    [
        ("/project/11111111", "/"),  # bare shell document
        ("/project/11111111/", "/"),  # trailing slash
        ("/project/11111111?x=1", "/?x=1"),  # query string
    ],
)
def test_shell_document_route_is_not_membership_gated(monkeypatch, opa_recorder, uri, expected_prefix):
    # The bare /project/<id> SPA shell document carries no project data of its
    # own, so the membership gate skips it: all three shapes normalize to a
    # stripped path of "/" (plus any query) and go on to OPA instead of being
    # 403'd here. There is no soft fallback to the user's own project -- a
    # foreign *deep link* is still denied (see the test below).
    #
    # Pins the gate only — the OPA decision is mocked here. The policy side
    # (bare root matching "/?<query>") is asserted by the rego test
    # test_allow_shell_root_with_query.
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check(uri, token=NON_MEMBER_TOKEN)

    assert resp.status_code == 200
    assert opa_recorder["input"]["requested_prefix"] == expected_prefix


@pytest.mark.parametrize(
    "uri",
    [
        "/project/11111111/datasets",  # shared deep link into a foreign project
        "/project/11111111/datasets/abc",  # nested route
        "/project/11111111/datasets?search=x",  # deep path plus query string
    ],
)
def test_foreign_deep_link_is_denied_for_non_member(monkeypatch, opa_recorder, uri):
    # Counterpart to the bare-shell exemption above: anything *under* the
    # prefix is a scoped request, so a non-member following a shared deep link
    # gets a hard 403 rather than being silently re-scoped. The bare shapes are
    # the only exemption -- a deep path never normalizes to "/".
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check(uri, token=NON_MEMBER_TOKEN)

    assert resp.status_code == 403
    assert "Project" not in resp.headers
    # Denied before OPA -> the policy was never consulted.
    assert "input" not in opa_recorder


@pytest.mark.parametrize(
    "claim",
    [
        {},  # projects key absent
        {"projects": None},  # present but null
        {"projects": "nonsense"},  # present but not a list (iterable str)
        {"projects": 5},  # present but non-iterable
        {"projects": [{"name": "no-id"}]},  # entries missing id
        {"projects": [{"id": ["x"]}]},  # entry id unhashable/non-str
        {"realm_access": None},  # realm_access present but null
        {"realm_access": "nonsense"},  # truthy but not a dict -> would raise
        {"realm_access": 5},  # truthy but not a dict -> would raise
        # `in` on a str matches substrings and on a dict matches keys, so these
        # would each be read as the admin role and skip the gate entirely.
        {"realm_access": {"roles": "admin"}},
        {"realm_access": {"roles": "xadminx"}},
        {"realm_access": {"roles": {"admin": 1}}},
    ],
)
def test_malformed_membership_claim_fails_closed(monkeypatch, opa_recorder, claim):
    # A non-admin whose membership claim is missing/null/malformed is denied on
    # a scoped service request -- fail closed, never crash.
    async def fake_fetch(identifier):
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)
    token = jwt.encode({"sub": "user", **claim}, "secret", algorithm="HS256")

    resp = _auth_check("/project/11111111/data-gallery-ui", token=token)

    assert resp.status_code == 403
    assert "Project" not in resp.headers


# --- the legacy `Project` cookie is gone with the UI that wrote it ---


def _cookie_header(value):
    # Sent as a raw Cookie header, the way a browser does; the shared TestClient
    # must not accumulate cookie state between tests.
    return {"cookie": f"Project={value}"}


@pytest.mark.parametrize(
    "extra_headers",
    [
        None,
        # Exactly what the removed landing page wrote: URL-encoded JSON with
        # name + id. It must now be inert -- no AII lookup, no header.
        _cookie_header("%7B%22name%22%3A%20%22p%22%2C%20%22id%22%3A%20%2211111111-2222-3333-4444-555555555555%22%7D"),
    ],
    ids=["no-cookie", "legacy-cookie-ignored"],
)
def test_unprefixed_request_carries_no_project(monkeypatch, opa_recorder, extra_headers):
    # Pins the cookie removal: an authenticated caller can no longer scope an
    # unprefixed request via the Project cookie — that ungated bypass is closed.
    called = False

    async def fake_fetch(identifier):
        nonlocal called
        called = True
        return PROJECT

    monkeypatch.setattr(main, "fetch_project", fake_fetch)

    resp = _auth_check("/kaapana-backend/client/datasets", extra_headers=extra_headers)

    assert resp.status_code == 200
    assert called is False
    assert opa_recorder["input"]["requested_prefix"] == "/kaapana-backend/client/datasets"
    assert "project" not in opa_recorder["input"]
    assert "Project" not in resp.headers


def test_client_supplied_x_forwarded_prefix_is_ignored(monkeypatch, opa_recorder):
    # auth-check runs as an entrypoint middleware, so traefik never sets
    # x-forwarded-prefix -- only a client can. Honouring it would let a caller
    # substitute "/" (allowed unconditionally by the policy) for the real path.
    resp = _auth_check("/kaapana-backend/client/datasets", extra_headers={"x-forwarded-prefix": "/"})

    assert resp.status_code == 200
    assert opa_recorder["input"]["requested_prefix"] == "/kaapana-backend/client/datasets"


# --- fetch_project shape validation (the finding-1 fix), tested directly ---


class _Resp:
    def __init__(self, payload, is_success=True):
        self._payload = payload
        self.is_success = is_success

    def json(self):
        return self._payload


@pytest.mark.parametrize(
    "payload, is_success, expected",
    [
        (PROJECT, True, PROJECT),  # real project object
        ([{"id": 1}], True, None),  # rights/roles list shape
        ({"detail": "nope"}, True, None),  # dict without id/short_id
        ({"id": "x"}, True, None),  # missing short_id
        (PROJECT, False, None),  # non-2xx
    ],
)
def test_fetch_project_shape_validation(monkeypatch, payload, is_success, expected):
    async def fake_get(url, timeout=None):
        return _Resp(payload, is_success=is_success)

    monkeypatch.setattr(main.client, "get", fake_get)

    result = asyncio.run(main.fetch_project("someid"))
    assert result == expected
