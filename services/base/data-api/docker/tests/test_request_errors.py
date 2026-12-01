"""Requests the database or the JSON layer cannot handle answer 4xx; every other failure stays a 500."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
import tokens
from app.db.models import DataEntityORM, MetadataEntryORM
from app.db.session import get_async_db
from app.main import app
from app.models.domain import Artifact, MetadataEntry
from app.models.events import EventAction, EventMessage, EventResource
from app.services.entity_repository import entity_from_orm
from app.services.event_bus import EventBus
from fastapi.params import Form
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

_QUERY = "/v1/entities/query"
_NON_FINITE_DETAIL = "Numbers must be finite; NaN, Infinity and values beyond ±1.8e308 are refused"


class _PostgresError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__(f"sqlstate {sqlstate}")
        self.sqlstate = sqlstate


class _FailingSession:
    """Stands in for the request's session; every statement raises ``error``."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def execute(self, *args, **kwargs):
        raise self.error

    async def scalar(self, *args, **kwargs):
        raise self.error


@pytest.fixture
def client_with_db():
    """``client_with_db(error)``: a client whose database session raises ``error`` on every statement."""

    def _client(error: BaseException) -> TestClient:
        app.dependency_overrides[get_async_db] = lambda: _FailingSession(error)
        return TestClient(app, raise_server_exceptions=False, headers=tokens.admin_headers())

    yield _client
    app.dependency_overrides.clear()


def _database_error(sqlstate: str | None) -> DBAPIError:
    return DBAPIError("SELECT 1", None, _PostgresError(sqlstate))


@pytest.mark.parametrize("sqlstate", ["22021", "22P05"], ids=["text", "jsonb"])
def test_nul_refused_by_the_database_is_400(client_with_db, sqlstate: str) -> None:
    resp = client_with_db(_database_error(sqlstate)).get("/v1/metadata/keys")
    assert (resp.status_code, resp.json()) == (400, {"detail": "Text must not contain NUL (\\u0000) characters"})


@pytest.mark.parametrize("sqlstate", ["22P02", "22001", "23505", None])
def test_other_database_errors_stay_500(client_with_db, sqlstate: str | None) -> None:
    assert client_with_db(_database_error(sqlstate)).get("/v1/metadata/keys").status_code == 500


def _post_raw(client: TestClient, path: str, body: str):
    return client.post(path, content=body.encode(), headers={"content-type": "application/json"})


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400", "-1.5e309"])
@pytest.mark.parametrize(
    "path, body",
    [
        (_QUERY, '{"where": {"type": "filter", "field": "metadata.k.a", "op": "eq", "value": %s}}'),
        (_QUERY, '{"where": {"type": "filter", "field": "metadata.k.a", "op": "gt", "value": %s}}'),
        # Fails validation; the 422 would echo the number and could not be rendered.
        (f"/v1/entities/{uuid4()}/metadata", '{"data": {"a": %s}}'),
        ("/v1/metadata/keys/k", '{"maximum": %s}'),
    ],
    ids=["eq", "gt", "invalid-attach", "schema"],
)
def test_non_finite_numbers_are_400_before_any_query(client_with_db, path: str, body: str, number: str) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = _post_raw(client, path, body % number)
    assert resp.status_code == 400
    assert resp.json() == {"detail": _NON_FINITE_DETAIL}


def test_finite_numbers_pass(client_with_db) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = _post_raw(client, f"/v1/entities/{uuid4()}/metadata", '{"data": {"a": [1.5e308, -2.5, 1e-400, 10e0]}}')
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["input"] == {"data": {"a": [1.5e308, -2.5, 0.0, 10.0]}}


@pytest.mark.parametrize("escape", ["\\ud800", "\\udfff", "x\\udc00y", "\\ude00\\ud83d"])
@pytest.mark.parametrize(
    "path, body",
    [
        (_QUERY, '{"where": {"type": "filter", "field": "metadata.k.a", "op": "eq", "value": ["%s"]}}'),
        (_QUERY, '{"where": {"type": "filter", "field": "%s", "op": "eq", "value": 1}}'),
        (f"/v1/entities/{uuid4()}/metadata", '{"data": {"%s": 1}}'),
    ],
    ids=["value", "field", "invalid-attach"],
)
def test_unpaired_surrogates_are_400_before_any_query(client_with_db, path: str, body: str, escape: str) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = _post_raw(client, path, body % escape)
    assert resp.status_code == 400
    assert resp.json() == {"detail": "JSON strings must not contain unpaired surrogates such as \\ud800"}


def test_a_surrogate_pair_is_one_character_and_passes(client_with_db) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = _post_raw(client, f"/v1/entities/{uuid4()}/metadata", '{"data": {"a": "\\ud83d\\ude00"}}')
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["input"] == {"data": {"a": "\U0001f600"}}


def nested(levels: int, leaf=1):
    """A JSON value of exactly ``levels`` nested objects and arrays, alternating."""
    value = leaf
    for level in range(levels):
        value = {"d": value} if level % 2 else [value]
    return value


@pytest.mark.parametrize(
    "path, body",
    [
        (_QUERY, lambda inner: {"where": {"type": "filter", "field": "metadata.k.a", "op": "eq", "value": inner(98)}}),
        # Fails validation; the 422 would echo the body.
        (f"/v1/entities/{uuid4()}/metadata", lambda inner: {"data": inner(99)}),
        ("/v1/metadata/keys/k", lambda inner: inner(100)),
    ],
    ids=["query", "invalid-attach", "schema"],
)
def test_json_nested_deeper_than_100_levels_is_400_before_any_query(client_with_db, path: str, body) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = client.post(path, json=body(lambda levels: nested(levels + 1)))
    assert (resp.status_code, resp.json()) == (400, {"detail": "JSON nested deeper than 100 levels is refused"})
    # 100 levels pass the parser: on to validation (422) or the database (500 here).
    assert client.post(path, json=body(nested)).status_code in (422, 500)


def test_a_schema_100_levels_deep_round_trips_through_its_event() -> None:
    event = EventMessage.build(EventResource.METADATA_KEY, EventAction.CREATED, key="k", schema=nested(100))
    sent = EventBus._encode_batch([event.model_dump(mode="json")])
    assert json.loads(sent)["data"]["schema"] == nested(100)


def test_every_json_body_is_parsed_strictly() -> None:
    from app.api.v1.endpoints.helpers import StrictJSONRoute

    def takes_json(route) -> bool:
        return isinstance(route, APIRoute) and route.body_field and not isinstance(route.body_field.field_info, Form)

    json_routes = [route for route in app.routes if takes_json(route)]
    assert len(json_routes) > 5
    assert [route.path for route in json_routes if not isinstance(route, StrictJSONRoute)] == []


def test_index_refuses_a_sort_before_any_query(client_with_db) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = client.post("/v1/entities/query/index", json={"sort": {"field": "metadata.k.a", "direction": "desc"}})
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("sort is not supported here")


@pytest.mark.parametrize(
    "body, status",
    [
        ({"group_by": "metadata.k.a", "aggregates": {"n": {"op": "avg", "field": "metadata.k.b"}}}, 422),
        ({"group_by": "metadata.k"}, 400),
        ({"group_by": "metadata.k.a", "sort": {"by": "n"}}, 400),
        ({"group_by": "metadata.k.a", "limit": 1001}, 422),
        ({"group_by": "metadata.k.a", "offset": 10**19}, 422),
        (
            {
                "group_by": "metadata.k.a",
                "limit": 1000,
                "aggregates": {m: {"op": "distinct", "field": f"metadata.k.{m}"} for m in "bc"},
            },
            422,
        ),
    ],
    ids=["unknown-op", "bare-key", "unknown-sort", "limit", "offset", "distinct-budget"],
)
def test_aggregate_refuses_a_bad_request_before_any_query(client_with_db, body: dict, status: int) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    assert client.post("/v1/entities/query/aggregate", json=body).status_code == status


@pytest.mark.parametrize(
    "path, body",
    [
        (_QUERY, lambda field: {"where": {"type": "filter", "field": field, "op": "eq", "value": 1}}),
        ("/v1/entities/query/aggregate", lambda field: {"group_by": field}),
    ],
    ids=["filter", "aggregate"],
)
def test_a_metadata_path_deeper_than_stored_json_is_400(client_with_db, path: str, body) -> None:
    # Compiled, a path of a few hundred segments overflowed the stack: a 500.
    client = client_with_db(AssertionError("the request reached the database"))
    resp = client.post(path, json=body("metadata.k." + ".".join(["a"] * 240)))
    assert (resp.status_code, resp.json()) == (400, {"detail": "A metadata path is at most 100 levels deep"})


@pytest.mark.parametrize("key", ["%2E", "%2E%2E"], ids=["dot", "dotdot"])
def test_dot_keys_are_refused_before_any_query(client_with_db, key: str) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = client.post(f"/v1/metadata/keys/{key}", json={"type": "object"})
    assert resp.status_code == 400
    assert "is not allowed" in resp.json()["detail"]


def test_schema_key_longer_than_its_column_is_422(client_with_db) -> None:
    client = client_with_db(AssertionError("the request reached the database"))
    resp = client.post(f"/v1/metadata/keys/{'k' * 256}", json={"type": "object"})
    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert (error["loc"], error["ctx"]) == (["path", "key"], {"max_length": 255})


@pytest.mark.parametrize(
    "model, field, limit",
    [
        (MetadataEntry, "key", "k" * 255),
        (Artifact, "id", "a" * 255),
        (Artifact, "filename", "f" * 512),
        (Artifact, "content_type", "c" * 255),
        (Artifact, "size_bytes", 2**63 - 1),
    ],
    ids=["metadata-key", "artifact-id", "filename", "content-type", "size"],
)
def test_values_beyond_their_column_fail_validation(model, field: str, limit: str | int) -> None:
    required = {"key": "k", "data": {}} if model is MetadataEntry else {"id": "a"}
    model.model_validate({**required, field: limit})
    with pytest.raises(ValidationError):
        model.model_validate({**required, field: limit + ("x" if isinstance(limit, str) else 1)})


@pytest.mark.parametrize("field", ["filename", "content_type"])
def test_artifact_text_without_nul(field: str) -> None:
    Artifact.model_validate({"id": "a", field: "a.b c/d"})
    with pytest.raises(ValidationError):
        Artifact.model_validate({"id": "a", field: "a\x00b"})


def test_entity_metadata_is_ordered_by_key() -> None:
    orm = DataEntityORM(
        id=uuid4(),
        alternative_identifiers=[],
        metadata_entries=[MetadataEntryORM(key=key, data={}) for key in ("b", "c", "a")],
    )
    assert [entry.key for entry in entity_from_orm(orm).metadata] == ["a", "b", "c"]
