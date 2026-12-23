import socket

import pytest
from app import dependencies
from app.api.v1.services.errors import ServiceError
from app.config import settings
from app.dependencies import get_db
from app.helm import HelmError
from app.main import STATUS_CODES, app
from asyncpg import CannotConnectNowError, TooManyConnectionsError
from sqlalchemy.exc import InterfaceError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

pytestmark = pytest.mark.asyncio


async def test_health(client):
    response = await client.get("/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_database_health(client):
    response = await client.get("/v1/health/db")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_database_health_answers_503_when_the_database_does_not_answer(client, monkeypatch):
    class _SessionWithoutDatabase:
        async def execute(self, statement):
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setitem(app.dependency_overrides, get_db, _SessionWithoutDatabase)

    response = await client.get("/v1/health/db")

    assert response.status_code == 503
    assert response.json() == {"detail": "The database does not answer."}


async def test_the_api_document_is_served(client):
    document = (await client.get("/openapi.json")).json()

    assert list(document["paths"]) == [
        "/v1/health",
        "/v1/health/db",
        "/v1/charts",
        "/v1/charts/{chart_id}",
        "/v1/releases",
        "/v1/releases/{release_id}",
        "/v1/releases/{release_id}/status",
    ]
    assert (await client.get("/docs")).status_code == 200


async def test_a_route_answers_503_when_helm_gives_no_answer(client):
    async def route_that_calls_helm():
        raise HelmError("helm install did not finish within 300 seconds.")

    # The test adds its own route, so that it does not depend on the routes of the service.
    app.add_api_route("/test-helm-error", route_that_calls_helm)
    try:
        response = await client.get("/test-helm-error")
    finally:
        app.router.routes.pop()

    assert response.status_code == 503
    assert response.json() == {"detail": "helm install did not finish within 300 seconds."}


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("connection refused"),
        TimeoutError(),
        socket.gaierror("name unknown"),
        InterfaceError("SELECT 1", {}, Exception("connection is closed")),
        CannotConnectNowError("the database system is starting up"),
        TooManyConnectionsError("sorry, too many clients already"),
        PoolTimeoutError("QueuePool limit reached"),
    ],
)
async def test_a_route_answers_503_when_the_database_does_not_answer(client, monkeypatch, error):
    class _SessionWithoutDatabase:
        async def scalars(self, statement):
            raise error

    monkeypatch.setitem(app.dependency_overrides, get_db, _SessionWithoutDatabase)

    response = await client.get("/v1/charts")

    assert response.status_code == 503
    assert response.json() == {"detail": "The database does not answer."}


async def test_the_routes_get_a_helm_with_the_time_limits_of_the_settings(monkeypatch):
    monkeypatch.setattr(settings, "HELM_CHANGE_TIMEOUT_S", 600)
    monkeypatch.setattr(settings, "HELM_CHECK_TIMEOUT_S", 20)
    monkeypatch.setattr(settings, "HELM_GRACE_S", 5)
    monkeypatch.setattr(dependencies, "Helm", lambda **time_limits: time_limits)

    assert dependencies.get_helm() == {"change_timeout_s": 600, "check_timeout_s": 20, "grace_s": 5}


async def test_the_routes_get_an_aii_with_the_address_of_the_settings(monkeypatch):
    monkeypatch.setattr(settings, "AII_SERVICE_URL", "http://aii.test")
    monkeypatch.setattr(dependencies, "Aii", lambda url: url)

    assert dependencies.get_aii() == "http://aii.test"


async def test_the_release_routes_answer_with_the_release_type(client):
    paths = (await client.get("/openapi.json")).json()["paths"]

    release = {"$ref": "#/components/schemas/Release"}
    list_answer = paths["/v1/releases"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    read_answer = paths["/v1/releases/{release_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert list_answer["items"] == release
    assert read_answer == release


async def test_the_status_route_answers_with_the_statuses_of_a_release(client):
    document = (await client.get("/openapi.json")).json()

    answer = document["paths"]["/v1/releases/{release_id}/status"]["get"]["responses"]["200"]
    schemas = document["components"]["schemas"]
    assert answer["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ReleaseState"}
    assert schemas["ReleaseState"]["properties"]["status"] == {"$ref": "#/components/schemas/ReleaseStatus"}
    assert schemas["ReleaseStatus"]["enum"] == [
        "pending",
        "deployed",
        "failed",
        "uninstalling",
        "missing",
        "unknown",
    ]
    for status in schemas["ReleaseStatus"]["enum"]:
        assert f"- `{status}`: " in schemas["ReleaseStatus"]["description"]


async def test_the_error_answers_of_the_chart_routes_have_a_type(client):
    paths = (await client.get("/openapi.json")).json()["paths"]

    error_answers = {
        ("post", "/v1/charts"): ["400", "409", "503"],
        ("post", "/v1/releases"): ["400", "409", "500", "503"],
        ("get", "/v1/charts"): ["503"],
        ("get", "/v1/charts/{chart_id}"): ["404", "503"],
        ("delete", "/v1/charts/{chart_id}"): ["404", "409", "503"],
        ("get", "/v1/releases"): ["503"],
        ("get", "/v1/releases/{release_id}"): ["404", "503"],
        ("get", "/v1/releases/{release_id}/status"): ["404", "503"],
        ("delete", "/v1/releases/{release_id}"): ["404", "409", "503"],
    }
    for (method, path), status_codes in error_answers.items():
        for status_code in status_codes:
            answer = paths[path][method]["responses"][status_code]
            assert answer["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorDetail"}


async def test_every_error_of_the_services_has_a_status_code():
    assert set(ServiceError.__subclasses__()) == set(STATUS_CODES)
