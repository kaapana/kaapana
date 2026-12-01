import pytest
from app import examples
from app.dependencies import get_db
from app.main import app

pytestmark = pytest.mark.asyncio


async def test_health(client):
    response = await client.get("/v1/health")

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


async def test_database_health(client):
    response = await client.get("/v1/health/db")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_content_schema_describes_helm_chart_content_json(client):
    schema = (await client.get("/v1/helm-chart-content-schema")).json()

    assert schema["title"] == "HelmChartContent"
    assert {"name", "version", "parameters"} <= schema["properties"].keys()
    assert schema["examples"] == [examples.HELM_CHART_CONTENT]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/v1/releases/dry-run", examples.DEPLOY_REQUEST),
        ("POST", "/v1/releases", examples.DEPLOY_REQUEST),
        ("GET", "/v1/releases", None),
        ("GET", "/v1/releases/7c1e4b9a-2f6d-4a83-b0c5-9e8d3f1a6b24", None),
        ("DELETE", "/v1/releases/7c1e4b9a-2f6d-4a83-b0c5-9e8d3f1a6b24", None),
    ],
)
async def test_a_route_without_implementation_answers_501(client, method, path, body):
    response = await client.request(method, path, json=body)

    assert response.status_code == 501
    assert response.json() == {"detail": "This route is not implemented yet."}


async def test_a_request_with_an_unknown_field_is_rejected(client):
    response = await client.post("/v1/releases", json={**examples.DEPLOY_REQUEST, "unknown": 1})

    assert response.status_code == 422


async def test_the_api_document_declares_the_registration_body_as_a_gzip_archive(client):
    document = (await client.get("/openapi.json")).json()
    registration = document["paths"]["/v1/applications/{application_id}/versions/{version}"]["put"]

    assert registration["requestBody"]["content"] == {
        "application/gzip": {"schema": {"type": "string", "format": "binary"}}
    }
    assert (await client.get("/docs")).status_code == 200
