"""Every route but /health needs a token, which the app passes on unread: data-api and storage-api verify it and check
the project rights."""

import pytest
import tokens
from app.main import app
from conftest import PROJECT, REFUSED_TOKEN, SERIES, STUDY, series_entity
from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("storage_api", "data_api")

_SERIES = f"/studies/{STUDY}/series/{SERIES}"
_READ = f"{_SERIES}/instances"


@pytest.fixture(autouse=True)
def entity(data_api) -> None:
    data_api.entities = [series_entity()]


@pytest.mark.parametrize(
    "sent",
    [{}, {"Authorization": "Basic dXNlcjpwYXNz"}, {"Authorization": "Bearer "}, {"x-forwarded-access-token": " "}],
    ids=["none", "basic", "empty-bearer", "empty-forwarded"],
)
def test_a_read_without_a_token_is_401_and_calls_no_service(storage_api, data_api, sent) -> None:
    response = TestClient(app).get(_READ, headers=sent)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert storage_api.requests == data_api.requests == []


def test_a_read_takes_the_token_from_x_forwarded_access_token(storage_api, data_api) -> None:
    token = tokens.token(read=[PROJECT])
    response = TestClient(app).get(_READ, headers={"x-forwarded-access-token": token})

    assert response.status_code == 200
    sent = data_api.requests + storage_api.requests
    assert {(request.url.host, request.headers["authorization"]) for request in sent} == {
        ("data-api.services.svc", f"Bearer {token}"),
        ("storage-api.services.svc", f"Bearer {token}"),
    }


def test_a_token_data_api_refuses_is_its_401_and_storage_api_is_not_called(storage_api, data_api) -> None:
    response = TestClient(app).get(_READ, headers={"Authorization": "Bearer not-a-jwt"})

    assert (response.status_code, response.json()["detail"]) == REFUSED_TOKEN[:2]
    assert response.headers["www-authenticate"] == "Bearer"
    assert [request.headers["authorization"] for request in data_api.requests] == ["Bearer not-a-jwt"]
    assert storage_api.requests == []


@pytest.mark.parametrize("route", ["/instances", "/instances/1.2.3.1"])
def test_a_token_storage_api_refuses_is_its_401(storage_api, route) -> None:
    storage_api.refusal = REFUSED_TOKEN

    response = TestClient(app).get(f"{_SERIES}{route}", headers=tokens.headers(tokens.token(read=[PROJECT])))

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("project", ["not json", '{"id": "not-a-uuid"}', '{"name": "p"}'])
def test_a_read_with_a_malformed_project_header_is_400_and_calls_no_service(storage_api, data_api, project) -> None:
    sent = {**tokens.headers(tokens.token()), "Project": project}
    response = TestClient(app).get(_READ, headers=sent)

    assert response.status_code == 400
    assert storage_api.requests == data_api.requests == []
