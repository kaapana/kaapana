"""Every route but /health needs a valid token, from either header, the WebSocket too."""

from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import tokens
from app.db.session import get_async_db
from app.main import app
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

_FOREIGN_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _NoRows:
    """A session whose every query finds nothing."""

    async def execute(self, *args, **kwargs):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))


@pytest.fixture
def client():
    app.dependency_overrides[get_async_db] = _NoRows
    yield TestClient(app)
    app.dependency_overrides.pop(get_async_db)


ROUTES = [
    ("GET", "/v1/entities"),
    ("GET", f"/v1/entities/{uuid4()}"),
    ("POST", "/v1/entities/query"),
    ("GET", "/v1/metadata/keys"),
    ("GET", f"/v1/entities/{uuid4()}/links?direction=outgoing"),
    ("POST", "/v1/artifacts/prune"),
]


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-jwt"}, id="garbage"),
        pytest.param({"Authorization": "Basic dTpw"}, id="other_scheme"),
        pytest.param({"Authorization": f"Bearer {tokens.token(exp=int(time.time()) - 60)}"}, id="expired"),
        pytest.param({"Authorization": f"Bearer {tokens.token(iss='https://evil.example')}"}, id="wrong_issuer"),
        pytest.param({"Authorization": f"Bearer {tokens.token(aud='other-client')}"}, id="wrong_audience"),
        pytest.param({"x-forwarded-access-token": tokens.token(signed_by=_FOREIGN_KEY)}, id="forged_signature"),
        pytest.param({"Authorization": f"Bearer {tokens.unsigned('HS256')}"}, id="hs256_keyed_with_the_public_key"),
        pytest.param({"Authorization": f"Bearer {tokens.unsigned('none')}"}, id="alg_none"),
    ],
)
@pytest.mark.parametrize("method, path", ROUTES, ids=[path for _, path in ROUTES])
def test_requests_without_a_valid_token_are_401(client, headers: dict, method: str, path: str) -> None:
    response = client.request(method, path, headers=headers, json={} if method == "POST" else None)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(tokens.admin_headers(), id="bearer"),
        pytest.param({"x-forwarded-access-token": tokens.token()}, id="forwarded"),
    ],
)
def test_a_valid_token_from_either_header_passes(client, headers: dict) -> None:
    assert client.get("/v1/metadata/keys", headers=headers).json() == []


def test_health_needs_no_token(client) -> None:
    assert client.get("/v1/health").status_code == 200


V1_ROUTES = [route for route in app.routes if route.path.startswith("/v1/") and route.path != "/v1/health"]


@pytest.mark.parametrize(
    "route", V1_ROUTES, ids=[f"{sorted(getattr(r, 'methods', ['WS']))}{r.path}" for r in V1_ROUTES]
)
def test_every_route_but_health_needs_a_token(client, route) -> None:
    # A route added to the wrong router fails here.
    path = re.sub(r"\{[^}]*\}", str(uuid4()), route.path)
    if isinstance(route, APIWebSocketRoute):
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(path):
                pass
        assert denied.value.status_code == 401
        return
    for method in route.methods:
        assert client.request(method, path).status_code == 401, method


def test_the_route_list_covers_the_api() -> None:
    assert len(V1_ROUTES) > 20 and any(isinstance(route, APIWebSocketRoute) for route in V1_ROUTES)


@pytest.mark.parametrize("raw", ["garbage", json.dumps({"name": "p"}), json.dumps({"id": "nope"})])
def test_an_unreadable_project_header_is_400(client, raw: str) -> None:
    response = client.get("/v1/entities", headers={**tokens.admin_headers(), "Project": raw})
    assert response.status_code == 400
    assert response.json()["detail"].startswith("Invalid Project header")


def test_the_websocket_refuses_a_missing_token(client) -> None:
    with pytest.raises(WebSocketDenialResponse) as denied:
        with client.websocket_connect("/v1/ws/events"):
            pass
    assert denied.value.status_code == 401


def test_the_websocket_accepts_a_forwarded_token(client) -> None:
    with client.websocket_connect("/v1/ws/events", headers={"x-forwarded-access-token": tokens.token()}):
        pass
