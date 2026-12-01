"""Every route but /health needs a valid token. storage-api resolves entities through data-api as the caller, with
the caller's Project header, and checks the data right in each entity's home project itself: the fake data-api
answers every caller, so each refusal here is storage-api's own."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import requests
import tokens
from app.auth import get_token_verifier
from app.main import app
from conftest import ENTITY, PROJECT
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from test_dicom_endpoints import _READS as _DICOM_READS
from test_dicom_endpoints import _Dicomweb
from test_location_endpoints import _located, _store_reads
from test_upload_endpoint import _upload

pytestmark = pytest.mark.usefixtures("stores", "data_api", "locations")

OTHER = "0b1e2f3a-4b5c-4d6e-8f70-112233445566"
_FOREIGN_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_ADMIN = tokens.token(admin=True)
_READER = tokens.token("reader", read=[PROJECT])
_WRITER = tokens.token("writer", write=[PROJECT])
_ELSEWHERE = tokens.token("elsewhere", read=[OTHER], write=[OTHER])
_BOTH = tokens.token("both", read=[PROJECT, OTHER], write=[PROJECT, OTHER])

V1_ROUTES = [route for route in app.routes if route.path.startswith("/v1/") and route.path != "/v1/health"]
# Each reads the entity's bytes or their locations; "{location}" is a location of the entity.
READS = [
    "locations",
    "locations/{location}/files",
    "locations/{location}/files/a.json",
    "locations/{location}/download",
    "download",
    *(f"dicom/{read}".rstrip("/") for read in _DICOM_READS),
]


@pytest.fixture(autouse=True)
def dicomweb(monkeypatch) -> None:
    """The PACS store's DICOMweb endpoint, which the DICOM reads ask."""
    monkeypatch.setattr(requests, "Session", _Dicomweb().session)


def _read(s3, locations, endpoint: str, headers: dict, entity_id: str = ENTITY) -> httpx.Response:
    s3.objects = {"p/e/a.json": b"{}"}
    location = _located(locations, entity_id)
    if endpoint.startswith("dicom"):
        _located(locations, entity_id, store="dcm4chee", study_uid="1.2", series_uid="1.2.3")
    client = TestClient(app, raise_server_exceptions=False, headers=headers)
    if endpoint == "download":
        return client.post("/v1/download", json={"entity_ids": [entity_id]})
    return client.get(f"/v1/entities/{entity_id}/{endpoint.format(location=location)}")


def _send(s3, locations, endpoint: str, headers: dict, entity_id: str = ENTITY) -> httpx.Response:
    """As ``_read``, and also an ``upload`` or a ``register`` of a location."""
    if endpoint == "upload":
        return _upload(entity_id=entity_id, headers=headers)
    if endpoint == "register":
        location = {"store": "minio", "locator": {"key": "k"}}
        return TestClient(app).post(f"/v1/entities/{entity_id}/locations", json=location, headers=headers)
    return _read(s3, locations, endpoint, headers, entity_id)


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
    ],
)
@pytest.mark.parametrize("route", V1_ROUTES, ids=[f"{sorted(r.methods)}{r.path}" for r in V1_ROUTES])
def test_every_route_but_health_refuses_a_missing_or_invalid_token(data_api, route, headers: dict) -> None:
    path = re.sub(r"\{[^}]*\}", str(uuid4()), route.path)
    for method in route.methods:
        response = TestClient(app).request(method, path, headers=headers)
        assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer"), method
    assert data_api.requests == []


def test_the_route_list_covers_the_api() -> None:
    assert len(V1_ROUTES) == 15
    assert {tuple(route.tags) for route in V1_ROUTES if "/dicom" in route.path} == {("dicom",)}
    assert {tuple(route.tags) for route in V1_ROUTES if "/dicom" not in route.path} == {(), ("admin",)}


def test_health_needs_no_token() -> None:
    assert TestClient(app).get("/v1/health").status_code == 200


def test_an_unreadable_openid_configuration_is_401(monkeypatch) -> None:
    html = httpx.Response(200, text="<html>maintenance</html>", request=httpx.Request("GET", "http://keycloak"))
    monkeypatch.setattr("data_api_auth.verify.httpx.get", lambda *args, **kwargs: html)
    get_token_verifier.cache_clear()
    try:
        response = TestClient(app).get(f"/v1/entities/{ENTITY}/locations", headers=tokens.admin_headers())
    finally:
        get_token_verifier.cache_clear()
    assert response.status_code == 401


@pytest.mark.parametrize("raw", ["garbage", json.dumps({"name": "p"}), json.dumps({"id": "nope"})])
def test_an_unreadable_project_header_is_400(data_api, raw: str) -> None:
    response = TestClient(app).get(
        f"/v1/entities/{ENTITY}/locations", headers={**tokens.admin_headers(), "Project": raw}
    )

    assert response.status_code == 400
    assert response.json()["detail"].startswith("Invalid Project header")
    assert data_api.requests == []


def test_data_api_gets_the_token_whose_rights_storage_api_checked(data_api) -> None:
    nobody = tokens.token("nobody")
    sent = {"Authorization": f"Bearer {nobody}", "x-forwarded-access-token": _ADMIN}

    response = TestClient(app).get(f"/v1/entities/{ENTITY}/locations", headers=sent)

    assert response.status_code == 403
    [lookup] = data_api.requests
    assert (lookup.headers["authorization"], lookup.headers["x-forwarded-access-token"]) == (f"Bearer {nobody}", nobody)


@pytest.mark.parametrize(
    "token, status",
    [(_ADMIN, 200), (_READER, 200), (_WRITER, 403), (_ELSEWHERE, 403)],
    ids=["admin", "reader", "writer_only", "reader_elsewhere"],
)
@pytest.mark.parametrize("endpoint", READS)
def test_reading_bytes_or_locations_needs_data_read_in_the_entity_project(
    s3, stores, locations, endpoint, token, status
) -> None:
    reads = _store_reads(stores)

    response = _read(s3, locations, endpoint, tokens.headers(token))

    assert response.status_code == status
    if status == 403:
        assert response.json() == {"detail": f"DATA_READ is not granted in project {PROJECT}"}
        assert reads == []


@pytest.mark.parametrize(
    "token, project, status",
    [(_ADMIN, None, 200), (_WRITER, None, 200), (_READER, None, 403), (_ELSEWHERE, None, 403), (_BOTH, OTHER, 403)],
    ids=["admin", "writer", "reader_only", "writer_elsewhere", "narrowed_to_another_project"],
)
def test_uploading_needs_data_write_in_the_entity_project_before_anything_is_written(
    s3, locations, token, project, status
) -> None:
    response = _upload(headers=tokens.headers(token, project))

    assert response.status_code == status
    if status == 403:
        assert (s3.calls, locations) == ([], [])


@pytest.mark.parametrize("token", [_READER, _WRITER], ids=["reader", "writer"])
@pytest.mark.parametrize("endpoint", [*READS, "upload"])
def test_an_entity_data_api_does_not_return_is_404_whatever_the_rights(s3, locations, endpoint, token) -> None:
    entity_id = str(uuid4())

    response = _send(s3, locations, endpoint, tokens.headers(token), entity_id)

    assert (response.status_code, response.json()) == (404, {"detail": f"Entity {entity_id} not found"})


def test_a_download_fails_whole_for_one_entity_without_data_read(data_api, stores, locations) -> None:
    other = data_api.add(project=OTHER)
    _located(locations)
    _located(locations, other)
    reads = _store_reads(stores)

    response = TestClient(app, headers=tokens.headers(_READER)).post(
        "/v1/download", json={"entity_ids": [ENTITY, other]}
    )

    assert (response.status_code, response.json()) == (403, {"detail": f"DATA_READ is not granted in project {OTHER}"})
    assert reads == []


def test_a_download_with_an_entity_not_found_is_404_before_any_other_lacks_data_read(data_api) -> None:
    other, unknown = data_api.add(project=OTHER), str(uuid4())

    response = TestClient(app, headers=tokens.headers(_READER)).post(
        "/v1/download", json={"entity_ids": [other, ENTITY, unknown]}
    )

    assert (response.status_code, response.json()) == (404, {"detail": f"Entity {unknown} not found"})


@pytest.mark.parametrize("token, status", [(_ADMIN, 200), (_BOTH, 403)], ids=["admin", "data_reader_and_writer"])
def test_only_admins_register_a_location(data_api, locations, token, status) -> None:
    response = TestClient(app).post(
        f"/v1/entities/{ENTITY}/locations",
        json={"store": "minio", "locator": {"key": "k"}},
        headers=tokens.headers(token),
    )

    assert response.status_code == status
    if status == 403:
        assert response.json() == {"detail": "Only admins may register locations"}
        assert (locations, data_api.requests) == ([], [])


@pytest.mark.parametrize("project", [PROJECT, None], ids=["narrowed", "unscoped"])
@pytest.mark.parametrize("endpoint", [*READS, "upload", "register"])
def test_data_api_gets_the_callers_project_header(s3, data_api, locations, endpoint, project) -> None:
    _send(s3, locations, endpoint, tokens.admin_headers(project))

    expected = None if project is None else json.dumps({"id": project})
    assert [request.headers.get("project") for request in data_api.requests] == [expected]


async def test_interleaved_requests_on_the_shared_client_each_send_their_own_token_and_project(
    monkeypatch, data_api
) -> None:
    from app.services import entities
    from data_api import shared_http_client

    both = asyncio.Barrier(2)

    async def together(request: httpx.Request) -> httpx.Response:
        await both.wait()
        return data_api.handle(request)

    monkeypatch.setattr(entities, "_http", shared_http_client(httpx.MockTransport(together)))
    sent = [tokens.headers(_READER, PROJECT), tokens.headers(_BOTH)]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://s") as client:
        answers = await asyncio.gather(
            *(client.get(f"/v1/entities/{ENTITY}/locations", headers=headers) for headers in sent)
        )

    assert [answer.status_code for answer in answers] == [200, 200]
    assert sorted(
        (request.headers["authorization"], request.headers.get("project")) for request in data_api.requests
    ) == [
        (f"Bearer {_BOTH}", None),
        (f"Bearer {_READER}", json.dumps({"id": PROJECT})),
    ]


def test_no_cookie_data_api_sets_goes_with_a_later_request(monkeypatch, data_api) -> None:
    from app.services import entities
    from data_api import shared_http_client

    def setting(request: httpx.Request) -> httpx.Response:
        response = data_api.handle(request)
        response.headers["set-cookie"] = "session=first-caller; Path=/"
        return response

    monkeypatch.setattr(entities, "_http", shared_http_client(httpx.MockTransport(setting)))

    for headers in (tokens.headers(_READER, PROJECT), tokens.admin_headers()):
        assert TestClient(app).get(f"/v1/entities/{ENTITY}/locations", headers=headers).status_code == 200

    assert [request.headers.get("cookie") for request in data_api.requests] == [None, None]


def test_the_app_shares_one_client_while_it_serves(monkeypatch, stores) -> None:
    from app.services import entities

    monkeypatch.setattr("app.main.get_stores", lambda: stores)
    with TestClient(app):
        shared = entities._http
        assert not shared.is_closed

    assert (shared.is_closed, entities._http) == (True, None)


async def test_without_the_shared_client_each_request_builds_its_own_and_one_warning_says_so(
    monkeypatch, caplog
) -> None:
    from app.services import entities

    monkeypatch.setattr(entities, "_http", None)
    monkeypatch.setattr(entities, "_unshared_warned", False)

    with caplog.at_level(logging.WARNING, logger="app.services.entities"):
        clients = [entities._data_api(SimpleNamespace(token="tok", project=None)) for _ in range(2)]

    assert [type(client._client) for client in clients] == [httpx.AsyncClient] * 2
    assert [record.getMessage() for record in caplog.records] == [
        "No shared HTTP client, as the app's lifespan did not run: every request builds its own"
    ]
    for client in clients:
        await client.aclose()


@pytest.mark.parametrize(
    "token, project, refused_in",
    [
        (_ADMIN, PROJECT, None),
        (_ADMIN, OTHER, PROJECT),
        (_BOTH, PROJECT, None),
        (_BOTH, OTHER, PROJECT),
        (_READER, OTHER, OTHER),
    ],
    ids=["admin_in_its_project", "admin_elsewhere", "reader_in_its_project", "reader_elsewhere", "header_not_granted"],
)
@pytest.mark.parametrize("endpoint", READS)
def test_the_project_header_narrows_the_data_right_as_well(s3, locations, endpoint, token, project, refused_in) -> None:
    response = _read(s3, locations, endpoint, tokens.headers(token, project))

    if refused_in is None:
        assert response.status_code == 200
    else:
        assert (response.status_code, response.json()) == (
            403,
            {"detail": f"DATA_READ is not granted in project {refused_in}"},
        )


@pytest.mark.parametrize(
    "headers, refused",
    [(tokens.admin_headers(), False), (tokens.admin_headers(PROJECT), True), (tokens.headers(_BOTH), True)],
    ids=["unscoped_admin", "admin_with_a_project_header", "reader_and_writer_of_every_project"],
)
@pytest.mark.parametrize("endpoint", [*READS, "upload"])
def test_an_entity_without_a_home_project_is_an_unscoped_admins_only(
    s3, data_api, locations, endpoint, headers, refused
) -> None:
    legacy = data_api.add(project=None)

    response = _send(s3, locations, endpoint, headers, legacy)

    if refused:
        assert (response.status_code, response.json()) == (404, {"detail": f"Entity {legacy} not found"})
    elif endpoint == "upload":
        # Past the access check; the store layout still needs the project.
        assert (response.status_code, response.json()) == (
            400,
            {"detail": "The entity has no value for layout variable {project_id}"},
        )
    else:
        assert response.status_code == 200
