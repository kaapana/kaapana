"""Every route but /health needs a valid token, from either header, the WebSocket too; the WebSocket sends what
the token may read until it expires."""

from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import tokens
from app.api.v1 import TOKEN_EXPIRED
from app.auth import get_token_verifier
from app.db.session import get_async_db
from app.main import app
from app.models.events import EventAction, EventMessage, EventResource
from app.services import event_bus
from app.services.event_bus import EventBus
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


def test_an_unreadable_openid_configuration_is_401(monkeypatch) -> None:
    html = httpx.Response(200, text="<html>maintenance</html>", request=httpx.Request("GET", "http://keycloak"))
    monkeypatch.setattr("data_api_auth.verify.httpx.get", lambda *args, **kwargs: html)
    get_token_verifier.cache_clear()
    try:
        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/v1/metadata/keys", headers=tokens.admin_headers())
    finally:
        get_token_verifier.cache_clear()
    assert response.status_code == 401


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


@pytest.mark.parametrize(
    "project, status", [(json.dumps({"id": str(uuid4())}), 403), ("garbage", 400)], ids=["not_granted", "unreadable"]
)
def test_the_websocket_refuses_a_project_header_as_http_does(client, project: str, status: int) -> None:
    sent = {**tokens.headers(tokens.token(read=[uuid4()])), "Project": project}
    with pytest.raises(WebSocketDenialResponse) as denied:
        with client.websocket_connect("/v1/ws/events", headers=sent):
            pass
    assert denied.value.status_code == status


class _Events:
    """A client of the events WebSocket in the test's own loop, so the test can broadcast to it."""

    def __init__(self, headers: dict[str, str]) -> None:
        self._to_app: asyncio.Queue = asyncio.Queue()
        self._from_app: asyncio.Queue = asyncio.Queue()
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/v1/ws/events",
            "raw_path": b"/v1/ws/events",
            "query_string": b"",
            "root_path": "",
            "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
            "subprotocols": [],
        }
        self._to_app.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self._to_app.get, self._from_app.put))

    async def receive(self, seconds: float = 5) -> dict:
        return await asyncio.wait_for(self._from_app.get(), seconds)

    async def events(self) -> list[dict]:
        """What it got until a schema event, which every subscriber gets."""
        await event_bus.get_event_bus().broadcast(
            EventMessage.build(EventResource.METADATA_KEY, EventAction.DELETED, key="settled")
        )
        received = []
        while (message := await self.receive())["type"] == "websocket.send":
            payload = json.loads(message["text"])
            received.extend(payload["batch"] if "batch" in payload else [payload])
            if received[-1]["data"] == {"key": "settled"}:
                return received[:-1]
        raise AssertionError(f"closed: {message}")

    async def close(self) -> None:
        self._to_app.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


@pytest.fixture
def bus(monkeypatch) -> EventBus:
    bus = EventBus()
    monkeypatch.setattr(event_bus, "_event_bus", bus)
    return bus


@pytest.mark.parametrize(
    "project, expected", [(None, ["e1", "e2"]), ("p1", ["e1"])], ids=["all_it_reads", "narrowed_by_project"]
)
async def test_the_websocket_sends_the_events_of_the_projects_the_token_reads(bus, project, expected) -> None:
    p1, p2, p3 = uuid4(), uuid4(), uuid4()
    caller = tokens.token("member", read=[p1, p2], write=[p3])
    client = _Events(tokens.headers(caller, p1 if project else None))
    assert (await client.receive())["type"] == "websocket.accept"

    for entity_id, home in (("e1", p1), ("e2", p2), ("e3", p3), ("legacy", None)):
        await bus.broadcast(EventMessage.build(EventResource.DATA_ENTITY, EventAction.CREATED, [home], id=entity_id))

    assert [event["data"]["id"] for event in await client.events()] == expected
    await client.close()


@pytest.mark.parametrize("seconds", [2, 4])
async def test_the_websocket_closes_when_the_token_expires(bus, seconds) -> None:
    expires = int(time.time()) + seconds
    client = _Events(tokens.headers(tokens.token(admin=True, exp=expires)))
    assert (await client.receive())["type"] == "websocket.accept"

    with pytest.raises(TimeoutError):
        await client.receive(seconds=expires - 0.1 - time.time())
    closed = await client.receive(seconds=2)

    assert (closed["type"], closed["code"]) == ("websocket.close", TOKEN_EXPIRED)
    await asyncio.wait_for(client.task, 5)
