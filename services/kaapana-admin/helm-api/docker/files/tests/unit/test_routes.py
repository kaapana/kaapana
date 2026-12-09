import pytest

pytestmark = pytest.mark.asyncio


async def test_health(client):
    response = await client.get("/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_the_api_document_is_served(client):
    document = (await client.get("/openapi.json")).json()

    assert list(document["paths"]) == ["/v1/health"]
    assert (await client.get("/docs")).status_code == 200
