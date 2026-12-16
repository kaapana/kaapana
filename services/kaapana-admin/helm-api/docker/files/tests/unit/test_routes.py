import pytest
from app.dependencies import get_db
from app.helm import HelmError
from app.main import app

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

    assert list(document["paths"]) == ["/v1/health", "/v1/health/db"]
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
