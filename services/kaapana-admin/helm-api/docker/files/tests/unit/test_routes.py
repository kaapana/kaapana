import pytest
from app.dependencies import get_db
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

    assert list(document["paths"]) == [
        "/v1/health",
        "/v1/health/db",
        "/v1/charts",
        "/v1/charts/{chart_id}",
        "/v1/releases",
    ]
    assert (await client.get("/docs")).status_code == 200


async def test_the_error_answers_of_the_chart_routes_have_a_type(client):
    paths = (await client.get("/openapi.json")).json()["paths"]

    error_answers = {
        ("post", "/v1/charts"): ["400", "409"],
        ("post", "/v1/releases"): ["400", "404", "409", "502"],
        ("get", "/v1/charts/{chart_id}"): ["404"],
        ("delete", "/v1/charts/{chart_id}"): ["404", "409"],
    }
    for (method, path), status_codes in error_answers.items():
        for status_code in status_codes:
            answer = paths[path][method]["responses"][status_code]
            assert answer["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorDetail"}
