"""Entity create / ensure contract against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API backed by real
Postgres, e.g.::

    DATA_API_LIVE_URL=http://localhost:8093/v1 python -m pytest tests/test_entities_live.py -q
"""

from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import tokens

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live entity tests")

_PERMISSIONS_SCHEMA = {
    "type": "object",
    "properties": {"project": {"type": "string"}, "owner": {"type": ["string", "null"]}},
    "additionalProperties": True,
}


def _identifier_where(identifier: str | list[str], project: str | None = None) -> dict:
    by_identifier = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier}
    if project is None:
        return by_identifier
    by_project = {"type": "filter", "field": "metadata.permissions.project", "op": "eq", "value": project}
    return {"type": "group", "op": "and", "children": [by_identifier, by_project]}


def _scoped_entity(identifier: str, project: str) -> dict:
    return {
        "alternative_identifiers": [identifier],
        "metadata": [{"key": "permissions", "data": {"project": project, "owner": None}, "artifacts": []}],
    }


@pytest_asyncio.fixture
async def unscoped_client():
    """An admin without a Project header, for entities of several projects."""
    async with httpx.AsyncClient(base_url=LIVE_URL, headers=tokens.admin_headers(), timeout=30.0) as c:
        yield c


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        base_url=LIVE_URL, headers=tokens.admin_headers(tokens.TEST_PROJECT), timeout=30.0
    ) as c:
        if (await c.get("/metadata/keys/permissions")).status_code != 200:
            (await c.post("/metadata/keys/permissions", json=_PERMISSIONS_SCHEMA)).raise_for_status()
        yield c


@pytest.mark.asyncio
async def test_post_on_existing_id_is_409_and_keeps_entity_and_links(client) -> None:
    parent, child = str(uuid4()), str(uuid4())
    for entity_id in (parent, child):
        (await client.post("/entities", json={"id": entity_id, "alternative_identifiers": ["kept"]})).raise_for_status()
    contains = {"target_id": child, "link_type": "contains"}
    (await client.post(f"/entities/{parent}/links", json=contains)).raise_for_status()

    again = await client.post("/entities", json={"id": parent})

    assert again.status_code == 409
    assert again.json()["detail"] == f"Entity {parent} already exists"
    assert (await client.get(f"/entities/{parent}")).json()["alternative_identifiers"] == ["kept"]
    from_parent = {"entity_id": parent, "link_type": "contains"}
    where = {"type": "filter", "field": "links", "op": "has_incoming_link", "value": from_parent}
    members = await client.post("/entities/query", json={"where": where})
    assert [entity["id"] for entity in members.json()["results"]] == [child]


@pytest.mark.asyncio
async def test_concurrent_creates_of_one_id_answer_409(client) -> None:
    entity_id = str(uuid4())
    responses = await asyncio.gather(*(client.post("/entities", json={"id": entity_id}) for _ in range(8)))
    assert sorted(r.status_code for r in responses) == [200] + [409] * 7


@pytest.mark.asyncio
async def test_post_without_id_mints_one(client) -> None:
    resp = await client.post("/entities", json={})
    assert resp.status_code == 200
    assert resp.json()["alternative_identifiers"] == []
    UUID(resp.json()["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry, detail",
    [
        ({"key": "unregistered-key", "data": {}}, "Metadata schema not registered for key 'unregistered-key'"),
        (
            {"key": "dataset", "data": {"description": "no name"}},
            "Metadata entry 'dataset' violates schema: 'name' is a required property",
        ),
    ],
)
@pytest.mark.parametrize("path", ["/entities", "/entities/ensure"])
async def test_create_and_ensure_validate_metadata_like_attach(client, entry: dict, detail: str, path: str) -> None:
    existing = str(uuid4())
    (await client.post("/entities", json={"id": existing})).raise_for_status()
    attach = await client.post(f"/entities/{existing}/metadata", json=entry)
    entity = {"id": str(uuid4()), "metadata": [entry]}
    by_id = {"type": "filter", "field": "id", "op": "eq", "value": entity["id"]}
    body = entity if path == "/entities" else {"where": by_id, "entity": entity}

    resp = await client.post(path, json=body)

    assert (attach.status_code, attach.json()["detail"]) == (400, detail)
    assert (resp.status_code, resp.json()) == (400, attach.json())
    assert (await client.get(f"/entities/{entity['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_ensure_validates_metadata_even_when_a_match_exists(client) -> None:
    existing = str(uuid4())
    (await client.post("/entities", json={"id": existing})).raise_for_status()
    by_id = {"type": "filter", "field": "id", "op": "eq", "value": existing}
    invalid = {"id": str(uuid4()), "metadata": [{"key": "dataset", "data": {}}]}

    resp = await client.post("/entities/ensure", json={"where": by_id, "entity": invalid})

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_ensure_without_match_on_a_taken_id_is_409(client) -> None:
    taken = str(uuid4())
    (await client.post("/entities", json={"id": taken})).raise_for_status()
    nothing = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": f"test:{uuid4()}"}

    resp = await client.post("/entities/ensure", json={"where": nothing, "entity": {"id": taken}})

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_lookup_by_identifier_scoped_by_project(client, unscoped_client) -> None:
    identifier = f"dicom-series:1.2.826.0.1.{uuid4().int}"
    project_a, project_b = str(uuid4()), str(uuid4())
    for project in (project_a, project_b):
        entity = {"id": str(uuid4()), **_scoped_entity(identifier, project)}
        (await unscoped_client.post("/entities", json=entity)).raise_for_status()

    unscoped = await unscoped_client.post("/entities/query", json={"where": _identifier_where(identifier)})
    scoped = await unscoped_client.post("/entities/query", json={"where": _identifier_where(identifier, project_a)})
    where = _identifier_where([identifier, "dicom-series:other"])
    any_of = await unscoped_client.post("/entities/query", json={"where": where})

    assert unscoped.json()["total_count"] == 2
    assert scoped.json()["total_count"] == 1
    assert scoped.json()["results"][0]["alternative_identifiers"] == [identifier]
    assert any_of.json()["total_count"] == 2


@pytest.mark.asyncio
async def test_identifier_field_rejects_other_operators(client) -> None:
    where = {"type": "filter", "field": "alternative_identifiers", "op": "eq", "value": "x"}
    resp = await client.post("/entities/query", json={"where": where})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Operator 'eq' is not supported for field 'alternative_identifiers'"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 5, "nul\x00"], ids=["null", "int", "nul"])
@pytest.mark.parametrize("path", ["/entities/query", "/entities/query/index", "/entities/ensure"])
async def test_identifier_filter_needs_strings_without_nul(client, path: str, value: object) -> None:
    where = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": value}
    body = {"where": where, "entity": {}} if path == "/entities/ensure" else {"where": where}

    resp = await client.post(path, json=body)

    assert resp.status_code == 400
    assert "'alternative_identifiers'" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/entities", "/entities/ensure"])
async def test_identifier_with_nul_is_422(client, path: str) -> None:
    entity = {"alternative_identifiers": ["nul\x00byte"]}
    nothing = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": []}
    body = entity if path == "/entities" else {"where": nothing, "entity": entity}
    assert (await client.post(path, json=body)).status_code == 422


@pytest.mark.asyncio
async def test_ensure_by_identifier_skips_existing(unscoped_client) -> None:
    identifier, project = f"workflow-task:demo/run-{uuid4()}/upload", str(uuid4())
    body = {"where": _identifier_where(identifier, project), "entity": _scoped_entity(identifier, project)}

    first = (await unscoped_client.post("/entities/ensure", json=body)).json()
    second = (await unscoped_client.post("/entities/ensure", json=body)).json()

    assert first["created"] is True
    assert second["created"] is False
    assert second["entity"]["id"] == first["entity"]["id"]
