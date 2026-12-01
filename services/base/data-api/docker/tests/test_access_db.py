"""Who may read and write which entities, through the HTTP API with real tokens.

Each test gets fresh projects: p1 to p3 hold an entity each (e1 to e3, owned by ``creator``), p4 none;
``legacy`` has no ``permissions`` entry. Callers: ``admin`` (realm admin); ``member`` reads p1 to p3 and
writes p1 and p3; ``p1member`` reads and writes p1; ``reader`` reads p1; ``writer`` writes p1 only;
``p2reader`` reads p2; ``outsider`` reads p1 and p3 but not p2; ``stranger`` holds nothing. Event subscribers:
``admin`` (unscoped) and a reader of each of p1 to p4, named after it.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with the migrations applied.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import tokens
from app.api.v1.endpoints import entities, queries
from app.api.v1.endpoints.helpers import broadcast_metadata_key_event
from app.db.session import get_async_db
from app.main import app
from app.models.events import EventAction
from app.services import artifact_store, entity_query, event_bus
from app.services.artifact_store import ArtifactStore
from app.services.event_bus import EventBus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="set DATA_API_TEST_DATABASE_URL to run the access tests")


@dataclass
class World:
    api: httpx.AsyncClient
    projects: dict[str, UUID]
    ids: dict[str, str]
    key: str
    """This test's own metadata key; every seeded entity carries it with ``{"v": <its name>}``."""

    def headers(self, who: str, project: str | None = None) -> dict[str, str]:
        p = self.projects
        rights = {
            "admin": {"admin": True},
            "member": {"read": [p["p1"], p["p2"], p["p3"]], "write": [p["p1"], p["p3"]]},
            "p1member": {"read": [p["p1"]], "write": [p["p1"]]},
            "reader": {"read": [p["p1"]]},
            "writer": {"write": [p["p1"]]},
            "p2reader": {"read": [p["p2"]]},
            "outsider": {"read": [p["p1"], p["p3"]]},
            "stranger": {},
        }[who]
        return tokens.headers(tokens.token(who, **rights), self.projects[project] if project else None)

    async def call(self, who: str, method: str, path: str, project: str | None = None, **kwargs) -> httpx.Response:
        for name, entity_id in self.ids.items():
            path = path.replace("{" + name + "}", entity_id)
        return await self.api.request(method, path, headers=self.headers(who, project), **kwargs)

    def permissions(self, project: str, owner: str | None = None) -> dict:
        return {"key": "permissions", "data": {"project": str(self.projects[project]), "owner": owner}}

    async def entity(self, who: str = "admin", project: str | None = None, **body) -> dict:
        response = await self.call(who, "POST", "/entities", project, json=body)
        response.raise_for_status()
        return response.json()


@pytest_asyncio.fixture
async def world(monkeypatch, tmp_path):
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

    async def session():
        async with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_async_db, session)
    monkeypatch.setattr(entities, "AsyncSessionLocal", factory)
    monkeypatch.setattr(queries, "AsyncSessionLocal", factory)
    monkeypatch.setattr(artifact_store, "_artifact_store", ArtifactStore(tmp_path))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/v1") as api:
        w = World(api, {f"p{i}": uuid4() for i in range(1, 5)}, {"unknown": str(uuid4())}, f"probe-{uuid4().hex}")
        (await w.call("admin", "POST", f"/metadata/keys/{w.key}", json={"type": "object"})).raise_for_status()
        for name in ("e1", "e2", "e3"):
            metadata = [w.permissions(f"p{name[1]}", owner="creator"), {"key": w.key, "data": {"v": name}}]
            w.ids[name] = (await w.entity(metadata=metadata))["id"]
        w.ids["legacy"] = str(uuid4())
        async with factory() as db:
            await db.execute(text("INSERT INTO data_entities (id) VALUES (:id)"), {"id": w.ids["legacy"]})
            await db.execute(
                text("""INSERT INTO metadata_entries (entity_id, key, data) VALUES (:id, :key, '{"v": "legacy"}')"""),
                {"id": w.ids["legacy"], "key": w.key},
            )
            await db.commit()
        yield w
    await engine.dispose()


# ---- reading one entity -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "who, project, target, status",
    [
        ("admin", None, "e1", 200),
        ("admin", None, "legacy", 200),
        ("admin", "p1", "e1", 200),
        ("admin", "p2", "e1", 404),
        ("admin", "p1", "legacy", 404),
        ("member", None, "e2", 200),
        ("member", "p1", "e2", 404),
        ("member", "p4", "e1", 403),
        ("reader", None, "e1", 200),
        ("reader", None, "e2", 404),
        ("reader", None, "legacy", 404),
        ("writer", None, "e1", 404),
        ("stranger", None, "e1", 404),
        ("member", None, "unknown", 404),
    ],
)
async def test_get_entity(world, who, project, target, status) -> None:
    response = await world.call(who, "GET", "/entities/{%s}" % target, project)
    assert response.status_code == status
    if status == 404:
        assert response.json() == {"detail": "Entity not found"}


@pytest.mark.parametrize("path", ["/entities/{e2}/links?direction=outgoing", "/entities/{e2}/links/counts"])
async def test_an_unreadable_entity_has_no_links_to_list(world, path) -> None:
    assert (await world.call("reader", "GET", path)).status_code == 404


async def test_an_unreadable_entity_has_no_artifact_to_download(world) -> None:
    upload = await world.call(
        "admin", "POST", "/entities/{e2}/metadata/%s/artifacts/a" % world.key, files={"file": io.BytesIO(b"x")}
    )
    upload.raise_for_status()

    assert (
        await world.call("p2reader", "GET", "/entities/{e2}/metadata/%s/artifacts/a" % world.key)
    ).status_code == 200
    assert (await world.call("reader", "GET", "/entities/{e2}/metadata/%s/artifacts/a" % world.key)).status_code == 404


# ---- writing one entity -------------------------------------------------------------------------

WRITES = {
    "attach": ("POST", "/entities/{target}/metadata", 200),
    "delete-entry": ("DELETE", "/entities/{target}/metadata/{key}", 200),
    "upload": ("POST", "/entities/{target}/metadata/{key}/artifacts/a", 200),
    "delete-entity": ("DELETE", "/entities/{target}", 204),
}


@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize(
    "who, project, target, allowed",
    [
        ("admin", None, "e1", True),
        ("admin", None, "legacy", True),
        ("admin", "p1", "e2", 404),
        ("member", None, "e1", True),
        ("member", "p1", "e1", True),
        ("member", None, "e2", 403),
        ("member", "p1", "e2", 404),
        ("member", "p2", "e2", 403),
        ("member", None, "legacy", 404),
        ("reader", None, "e1", 403),
        ("writer", None, "e1", 404),
        ("stranger", None, "e1", 404),
    ],
)
async def test_writes_need_metadata_write_in_the_entity_project(world, write, who, project, target, allowed) -> None:
    method, path, success = WRITES[write]
    path = path.format(target="{%s}" % target, key=world.key)
    kwargs = {"files": {"file": io.BytesIO(b"x")}} if write == "upload" else {}
    if write == "attach":
        kwargs = {"json": {"key": world.key, "data": {"v": "changed"}}}
    response = await world.call(who, method, path, project, **kwargs)
    assert response.status_code == (success if allowed is True else allowed)
    if allowed is not True:
        # Nothing was written.
        assert (await world.call("admin", "GET", "/entities/{%s}" % target)).json()["metadata"][-1]["data"] == {
            "v": target
        }


# ---- creating: the new entity's project ---------------------------------------------------------


@pytest.mark.parametrize(
    "who, project, sent, status, home, owner",
    [
        ("admin", None, None, 400, None, None),
        ("admin", "p1", None, 200, "p1", "admin"),
        ("admin", None, ("p3", "someone"), 200, "p3", "someone"),
        ("admin", "p1", ("p2", None), 403, None, None),
        ("member", "p1", None, 200, "p1", "member"),
        ("member", None, ("p1", "someone"), 200, "p1", "member"),
        ("member", None, ("p2", None), 403, None, None),
        ("member", "p1", ("p3", None), 403, None, None),
        ("member", None, None, 400, None, None),
        ("reader", "p1", None, 403, None, None),
        ("stranger", "p1", None, 403, None, None),
    ],
)
async def test_create_stamps_the_project_and_owner(world, who, project, sent, status, home, owner) -> None:
    metadata = [world.permissions(*sent)] if sent else []
    response = await world.call(who, "POST", "/entities", project, json={"metadata": metadata})
    assert response.status_code == status
    if status == 200:
        [entry] = [m for m in response.json()["metadata"] if m["key"] == "permissions"]
        assert entry["data"] == {"project": str(world.projects[home]), "owner": owner}


@pytest.mark.parametrize(
    "project",
    ["not-a-uuid", None, 5, "{%s}" % uuid4(), str(uuid4()).upper()],
    ids=["text", "null", "number", "braced", "uppercase"],
)
async def test_create_refuses_a_permissions_entry_without_a_canonical_project_uuid(world, project) -> None:
    metadata = [{"key": "permissions", "data": {"project": project, "owner": None}}]
    response = await world.call("admin", "POST", "/entities", "p1", json={"metadata": metadata})
    assert response.status_code == 400


# ---- moving: a new permissions project ----------------------------------------------------------


@pytest.mark.parametrize(
    "who, project, target, destination, status",
    [
        ("member", None, "e1", "p3", 200),
        ("member", "p1", "e1", "p3", 200),
        ("member", "p1", "e1", "p2", 403),
        ("member", "p3", "e1", "p3", 404),
        ("member", None, "e2", "p1", 403),
        ("member", None, "legacy", "p1", 404),
        ("admin", "p1", "e1", "p4", 200),
        ("admin", None, "legacy", "p1", 200),
        ("reader", None, "e1", "p1", 403),
    ],
)
async def test_move(world, who, project, target, destination, status) -> None:
    entry = world.permissions(destination, owner="someone")
    response = await world.call(who, "POST", "/entities/{%s}/metadata" % target, project, json=entry)
    assert response.status_code == status
    moved = (await world.call("admin", "GET", "/entities/{%s}" % target)).json()
    homes = [m["data"] for m in moved["metadata"] if m["key"] == "permissions"]
    if status == 200:
        # Only an admin attributes the entity to someone else.
        owner = "someone" if who == "admin" else "creator"
        assert homes == [{"project": str(world.projects[destination]), "owner": owner}]
    else:
        assert homes == (
            [] if target == "legacy" else [{"project": str(world.projects[f"p{target[1]}"]), "owner": "creator"}]
        )


@pytest.mark.parametrize("sent, owner", [({}, "creator"), ({"owner": None}, None)], ids=["absent", "null"])
async def test_an_admin_move_keeps_the_owner_unless_it_names_one(world, sent, owner) -> None:
    entry = {"key": "permissions", "data": {"project": str(world.projects["p4"]), **sent}}
    (await world.call("admin", "POST", "/entities/{e1}/metadata", json=entry)).raise_for_status()
    moved = (await world.call("admin", "GET", "/entities/{e1}")).json()
    homes = [m["data"] for m in moved["metadata"] if m["key"] == "permissions"]
    assert homes == [{"project": str(world.projects["p4"]), "owner": owner}]


async def test_a_moved_entity_leaves_the_old_project(world) -> None:
    (await world.call("member", "POST", "/entities/{e1}/metadata", json=world.permissions("p3"))).raise_for_status()
    assert (await world.call("reader", "GET", "/entities/{e1}")).status_code == 404


async def test_a_permissions_entry_without_a_project_is_refused(world) -> None:
    entry = {"key": "permissions", "data": {"owner": None}}
    assert (await world.call("admin", "POST", "/entities/{e1}/metadata", json=entry)).status_code == 400


@pytest.mark.parametrize("who", ["admin", "member"])
async def test_the_permissions_entry_cannot_be_deleted(world, who) -> None:
    response = await world.call(who, "DELETE", "/entities/{e1}/metadata/permissions")
    assert response.status_code == 400
    assert (await world.call("reader", "GET", "/entities/{e1}")).status_code == 200


# ---- lists, queries, counts, fields, traversal ---------------------------------------------------

VISIBLE = [
    ("admin", None, {"e1", "e2", "e3", "legacy"}),
    ("admin", "p1", {"e1"}),
    ("member", None, {"e1", "e2", "e3"}),
    ("member", "p2", {"e2"}),
    ("reader", None, {"e1"}),
    ("stranger", None, set()),
]


def _names(world: World, ids) -> set[str]:
    return {name for name, entity_id in world.ids.items() if entity_id in set(ids)}


@pytest.mark.parametrize("who, project, visible", VISIBLE)
async def test_query_count_and_index_cover_the_scope(world, who, project, visible) -> None:
    where = {"type": "filter", "field": f"metadata.{world.key}", "op": "has_key"}
    page = (await world.call(who, "POST", "/entities/query", project, json={"where": where})).json()
    index = (await world.call(who, "POST", "/entities/query/index", project, json={"where": where})).json()

    assert _names(world, [r["id"] for r in page["results"]]) == visible
    assert page["total_count"] == len(visible)
    assert _names(world, index["items"]) == visible
    assert index["total_count"] == len(visible)


@pytest.mark.parametrize("who, project, visible", VISIBLE)
async def test_aggregate_covers_the_scope(world, who, project, visible) -> None:
    body = {"group_by": f"metadata.{world.key}.v", "aggregates": {"n": {"op": "count"}}}
    response = await world.call(who, "POST", "/entities/query/aggregate", project, json=body)

    assert response.json() == {"groups": [{"key": name, "aggregates": {"n": 1}} for name in sorted(visible)]}


async def _shared_group(world: World) -> dict:
    """A group "shared" of two entities in p1 and one in p2, under a key whose "n" is a number; the request body."""
    key = f"numbers-{uuid4().hex}"
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    (await world.call("admin", "POST", f"/metadata/keys/{key}", json=schema)).raise_for_status()
    for project, n, m in (("p1", 2**53 + 1, True), ("p1", 2, "CT"), ("p2", 1000, False)):
        await world.entity(metadata=[world.permissions(project), {"key": key, "data": {"g": "shared", "n": n, "m": m}}])
    aggregates = {
        "n": {"op": "count"},
        "sum": {"op": "sum", "field": f"metadata.{key}.n"},
        "max": {"op": "max", "field": f"metadata.{key}.n"},
        "values": {"op": "distinct", "field": f"metadata.{key}.m"},
    }
    return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}


@pytest.mark.parametrize(
    "who, project, aggregates",
    [
        ("reader", None, {"n": 2, "sum": 2**53 + 3, "max": 2**53 + 1, "values": ["CT", True]}),
        ("member", "p2", {"n": 1, "sum": 1000, "max": 1000, "values": [False]}),
        ("member", None, {"n": 3, "sum": 2**53 + 1003, "max": 2**53 + 1, "values": ["CT", False, True]}),
    ],
)
async def test_a_group_across_projects_aggregates_the_readable_members_only(world, who, project, aggregates) -> None:
    body = await _shared_group(world)
    response = await world.call(who, "POST", "/entities/query/aggregate", project, json=body)
    assert response.json() == {"groups": [{"key": "shared", "aggregates": aggregates}]}


async def test_aggregate_in_a_project_outside_the_rights_is_403(world) -> None:
    body = await _shared_group(world)
    assert (await world.call("member", "POST", "/entities/query/aggregate", "p4", json=body)).status_code == 403


async def test_aggregate_refuses_a_distinct_over_the_cap(world, monkeypatch) -> None:
    monkeypatch.setattr(entity_query, "MAX_DISTINCT_VALUES", 2)
    response = await world.call("admin", "POST", "/entities/query/aggregate", json=await _shared_group(world))
    assert (response.status_code, response.json()) == (
        422,
        {
            "detail": "Aggregate 'values' has more than 2 distinct values in a group; narrow the query or use count_distinct"
        },
    )


async def test_ignore_case_works_wherever_a_filter_is_taken(world) -> None:
    where = {"type": "filter", "field": f"metadata.{world.key}.v", "op": "eq", "value": "E1", "ignore_case": True}
    aggregate = {"where": where, "group_by": f"metadata.{world.key}.v", "aggregates": {"n": {"op": "count"}}}

    query = (await world.call("admin", "POST", "/entities/query", json={"where": where})).json()
    index = (await world.call("admin", "POST", "/entities/query/index", json={"where": where})).json()
    groups = (await world.call("admin", "POST", "/entities/query/aggregate", json=aggregate)).json()["groups"]
    ensured = (await world.call("admin", "POST", "/entities/ensure", "p1", json={"where": where, "entity": {}})).json()
    refused = await world.call("admin", "POST", "/entities/query", json={"where": {**where, "op": "gt"}})

    assert [r["id"] for r in query["results"]] == index["items"] == [world.ids["e1"]]
    assert groups == [{"key": "e1", "aggregates": {"n": 1}}]
    assert (ensured["created"], ensured["entity"]["id"]) == (False, world.ids["e1"])
    assert (refused.status_code, refused.json()) == (
        400,
        {"detail": f"ignore_case has no meaning for operator 'gt' on field 'metadata.{world.key}.v'"},
    )


@pytest.mark.parametrize("who, project, visible", VISIBLE)
async def test_field_listing_and_values_sample_the_scope(world, who, project, visible) -> None:
    fields = (await world.call(who, "GET", f"/metadata/keys/{world.key}/fields", project)).json()
    values = (await world.call(who, "GET", f"/metadata/keys/{world.key}/field-values?path=v", project)).json()

    assert (fields["total_entries"], fields["sampled_entries"]) == (len(visible), len(visible))
    assert set(values["values"]) == visible


@pytest.mark.parametrize(
    "who, project, descendants",
    [("admin", None, {"e2", "e3"}), ("member", None, {"e2", "e3"}), ("member", "p2", {"e2"}), ("reader", None, set())],
)
async def test_traversal_returns_readable_entities_only(world, who, project, descendants) -> None:
    await _chain(world)

    page = (await world.call(who, "POST", "/entities/query", project, json={"where": _reach(world, "e1")})).json()

    assert _names(world, [r["id"] for r in page["results"]]) == descendants


async def _chain(world: World) -> None:
    """e1 -> e2 -> e3, all ``contains``."""
    for source, target in (("e1", "e2"), ("e2", "e3")):
        link = {"target_id": world.ids[target], "link_type": "contains"}
        (await world.call("admin", "POST", "/entities/{%s}/links" % source, json=link)).raise_for_status()


def _reach(world: World, anchor: str, op: str = "descendant_of") -> dict:
    return {
        "type": "filter",
        "field": "links",
        "op": op,
        "value": {"entity_id": world.ids[anchor], "link_type": "contains"},
    }


@pytest.mark.parametrize("op, anchor, far_end", [("descendant_of", "e1", "e3"), ("ancestor_of", "e3", "e1")])
async def test_traversal_does_not_pass_through_an_unreadable_entity(world, op, anchor, far_end) -> None:
    # e2 is the only path, and only the outsider cannot read it.
    await _chain(world)
    where = {"where": _reach(world, anchor, op)}

    outsider = (await world.call("outsider", "POST", "/entities/query", json=where)).json()
    member = (await world.call("member", "POST", "/entities/query", json=where)).json()

    assert _names(world, [r["id"] for r in outsider["results"]]) == set()
    assert far_end in _names(world, [r["id"] for r in member["results"]])


async def test_ensure_does_not_find_a_match_through_another_project(world) -> None:
    await _chain(world)
    by_id = {"type": "filter", "field": "id", "op": "eq", "value": world.ids["e3"]}
    where = {"type": "group", "op": "and", "children": [_reach(world, "e1"), by_id]}

    ensured = (await world.call("admin", "POST", "/entities/ensure", "p3", json={"where": where, "entity": {}})).json()

    assert ensured["created"] is True


@pytest.mark.parametrize("who, project, visible", [v for v in VISIBLE if v[0] != "admin" or v[1]])
async def test_listings_cover_the_scope(world, who, project, visible) -> None:
    listed = (await world.call(who, "GET", "/entities?limit=10000", project)).json()["items"]
    records = (await world.call(who, "GET", "/entities/records?limit=10000", project)).json()["items"]
    index = (await world.call(who, "GET", "/entities/index/full", project)).json()

    assert set(listed) == set(r["id"] for r in records) == set(index["items"])
    assert _names(world, listed) == visible and len(listed) == len(visible) == index["total_count"]


async def test_an_unscoped_admin_lists_legacy_entities(world) -> None:
    listed = (await world.call("admin", "GET", "/entities/index/full")).json()["items"]
    assert {"e1", "e2", "e3", "legacy"} <= _names(world, listed)


CURSORED = {
    "list": ("GET", "/entities?cursor={%s}", lambda key: None),
    "records": ("GET", "/entities/records?cursor={%s}", lambda key: None),
    "query": ("POST", "/entities/query", lambda key: {}),
    "sorted-query": ("POST", "/entities/query", lambda key: {"sort": {"field": f"metadata.{key}.v"}}),
    "index": ("POST", "/entities/query/index", lambda key: {}),
}


@pytest.mark.parametrize("read", CURSORED)
async def test_a_cursor_must_be_readable(world, read) -> None:
    # Else an unreadable entity's position in the order leaks, by binary search if sorted.
    method, path, body = CURSORED[read]
    for cursor, status in (("e1", 200), ("e2", 400)):
        sent = body(world.key)
        kwargs = {} if sent is None else {"json": {**sent, "cursor": world.ids[cursor]}}
        assert (await world.call("reader", method, path.replace("%s", cursor), **kwargs)).status_code == status


# ---- ensure -------------------------------------------------------------------------------------


def _ensure_body(identifier: str, **entity) -> dict:
    where = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier}
    return {"where": where, "entity": {"alternative_identifiers": [identifier], **entity}}


async def test_ensure_creates_in_the_header_project_then_finds_it(world) -> None:
    body = _ensure_body(f"id:{uuid4()}")
    first = (await world.call("member", "POST", "/entities/ensure", "p1", json=body)).json()
    again = (await world.call("member", "POST", "/entities/ensure", "p1", json=body)).json()

    assert (first["created"], again["created"]) == (True, False)
    assert again["entity"]["id"] == first["entity"]["id"]
    assert first["entity"]["metadata"][0]["data"] == {"project": str(world.projects["p1"]), "owner": "member"}


async def test_ensure_looks_up_in_the_new_entity_project_only(world) -> None:
    identifier = f"id:{uuid4()}"
    elsewhere = await world.entity(alternative_identifiers=[identifier], metadata=[world.permissions("p3")])

    found = (await world.call("member", "POST", "/entities/ensure", "p1", json=_ensure_body(identifier))).json()

    assert found["created"] is True and found["entity"]["id"] != elsewhere["id"]


@pytest.mark.parametrize(
    "who, project, status",
    [("reader", "p1", 403), ("writer", "p1", 403), ("stranger", "p1", 403), ("admin", None, 400), ("admin", "p4", 200)],
)
async def test_ensure_needs_read_and_write_in_the_project(world, who, project, status) -> None:
    response = await world.call(who, "POST", "/entities/ensure", project, json=_ensure_body(f"id:{uuid4()}"))
    assert response.status_code == status


# ---- links --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "who, project, source, target, status",
    [
        ("member", None, "e1", "e2", 200),
        ("member", None, "e2", "e1", 403),
        ("member", "p1", "e1", "e2", 200),
        ("p1member", "p1", "e1", "e2", 404),
        ("member", "p3", "e1", "e3", 404),
        ("member", None, "e1", "legacy", 404),
        ("reader", None, "e1", "e2", 403),
        ("p2reader", None, "e1", "e2", 404),
        ("stranger", None, "e1", "e2", 404),
        ("admin", None, "legacy", "e1", 200),
    ],
)
async def test_creating_a_link_needs_write_on_the_source_and_read_on_the_target(
    world, who, project, source, target, status
) -> None:
    link = {"target_id": world.ids[target], "link_type": "related"}
    assert (await world.call(who, "POST", "/entities/{%s}/links" % source, project, json=link)).status_code == status


@pytest.mark.parametrize("who, status", [("member", 204), ("reader", 403), ("p2reader", 404), ("stranger", 404)])
async def test_deleting_a_link_needs_write_on_the_source(world, who, status) -> None:
    link = {"target_id": world.ids["e2"], "link_type": "related"}
    link_id = (await world.call("admin", "POST", "/entities/{e1}/links", json=link)).json()["id"]
    assert (await world.call(who, "DELETE", f"/entities/{{e1}}/links/{link_id}")).status_code == status


@pytest.mark.parametrize(
    "who, anchor, direction, peer",
    [("reader", "e1", "outgoing", "e2"), ("p2reader", "e2", "incoming", "e1")],
)
async def test_a_link_shows_its_foreign_end_to_readers_of_either_end(world, who, anchor, direction, peer) -> None:
    link = {"target_id": world.ids["e2"], "link_type": "related"}
    (await world.call("admin", "POST", "/entities/{e1}/links", json=link)).raise_for_status()

    [listed] = (await world.call(who, "GET", f"/entities/{{{anchor}}}/links?direction={direction}")).json()["items"]
    counts = (await world.call(who, "GET", f"/entities/{{{anchor}}}/links/counts")).json()

    assert (listed["source_id"], listed["target_id"], listed["link_type"]) == (
        world.ids["e1"],
        world.ids["e2"],
        "related",
    )
    assert counts[direction] == {"related": 1}
    assert (await world.call(who, "GET", "/entities/{%s}" % peer)).status_code == 404


async def test_an_incoming_link_shows_its_properties_to_readers_of_its_source_only(world) -> None:
    link = {"target_id": world.ids["e1"], "link_type": "related", "properties": {"note": "of p2"}}
    (await world.call("admin", "POST", "/entities/{e2}/links", json=link)).raise_for_status()

    async def listed(who: str, anchor: str, direction: str) -> dict:
        [item] = (await world.call(who, "GET", f"/entities/{{{anchor}}}/links?direction={direction}")).json()["items"]
        return item["properties"]

    assert await listed("reader", "e1", "incoming") == {}
    assert await listed("member", "e1", "incoming") == {"note": "of p2"}
    assert await listed("p2reader", "e2", "outgoing") == {"note": "of p2"}


# ---- schemas ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "who, project, status",
    [
        ("member", None, 200),
        ("member", "p2", 403),
        ("reader", None, 403),
        ("stranger", None, 403),
        ("admin", "p4", 200),
    ],
)
async def test_registering_a_new_key_needs_metadata_write_somewhere(world, who, project, status) -> None:
    response = await world.call(who, "POST", f"/metadata/keys/new-{uuid4().hex}", project, json={"type": "object"})
    assert response.status_code == status


async def test_only_admins_replace_or_delete_a_schema(world) -> None:
    key = f"new-{uuid4().hex}"
    (await world.call("member", "POST", f"/metadata/keys/{key}", json={"type": "object"})).raise_for_status()

    assert (await world.call("member", "POST", f"/metadata/keys/{key}", json={"type": "object"})).status_code == 403
    assert (await world.call("member", "DELETE", f"/metadata/keys/{key}")).status_code == 403
    assert (await world.call("admin", "POST", f"/metadata/keys/{key}", json={"type": "string"})).status_code == 200
    assert (await world.call("stranger", "GET", f"/metadata/keys/{key}")).json()["schema"] == {"type": "string"}
    assert key in (await world.call("stranger", "GET", "/metadata/keys")).json()
    assert (await world.call("admin", "DELETE", f"/metadata/keys/{key}")).status_code == 204


async def test_the_schema_of_an_unregistered_key_is_not_found(world) -> None:
    response = await world.call("stranger", "GET", f"/metadata/keys/new-{uuid4().hex}")
    assert (response.status_code, response.json()) == (404, {"detail": "Metadata schema not found"})


# ---- maintenance --------------------------------------------------------------------------------


@pytest.mark.parametrize("who, project, status", [("admin", None, 200), ("admin", "p1", 200), ("member", None, 403)])
async def test_pruning_artifacts_is_for_admins(world, who, project, status) -> None:
    assert (await world.call(who, "POST", "/artifacts/prune", project)).status_code == status


# ---- events -------------------------------------------------------------------------------------


class _Subscriber:
    """A WebSocket client of the event bus."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    async def accept(self) -> None:
        pass

    async def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.events.extend(payload["batch"] if "batch" in payload else [payload])

    async def close(self, code: int = 1000) -> None:
        pass


@pytest_asyncio.fixture
async def subscribers(world, monkeypatch) -> dict[str, _Subscriber]:
    bus = EventBus()
    monkeypatch.setattr(event_bus, "_event_bus", bus)
    scopes = {"admin": None} | {name: frozenset({world.projects[name]}) for name in ("p1", "p2", "p3", "p4")}
    subscribers = {name: _Subscriber() for name in scopes}
    for name, scope in scopes.items():
        await bus.connect(subscribers[name], scope)
    return subscribers


async def _received(subscribers: dict[str, _Subscriber], resource: str, item_id: str) -> dict[str, list[str]]:
    """The actions of each subscriber's events about the item (an id, or a schema's key), once those broadcast so
    far have arrived."""
    settled = f"settled-{uuid4().hex}"
    # Broadcast as the endpoints broadcast, so it arrives after their events; every subscriber gets it.
    await broadcast_metadata_key_event(EventAction.DELETED, settled)
    deadline = time.monotonic() + 10
    while not all(any(e["data"].get("key") == settled for e in s.events) for s in subscribers.values()):
        assert time.monotonic() < deadline, "the events did not arrive"
        await asyncio.sleep(0.01)
    return {
        name: [
            e["action"]
            for e in s.events
            if e["resource"] == resource and e["data"].get("id", e["data"].get("key")) == item_id
        ]
        for name, s in subscribers.items()
    }


async def test_an_entity_event_reaches_the_readers_of_its_project_also_its_delete(world, subscribers) -> None:
    entity_id = (await world.entity(metadata=[world.permissions("p1")]))["id"]
    world.ids["new"] = entity_id
    entry = {"key": world.key, "data": {"v": "new"}}
    (await world.call("admin", "POST", "/entities/{new}/metadata", json=entry)).raise_for_status()
    upload = "/entities/{new}/metadata/%s/artifacts/a" % world.key
    (await world.call("admin", "POST", upload, files={"file": io.BytesIO(b"x")})).raise_for_status()
    (await world.call("admin", "DELETE", "/entities/{new}/metadata/%s" % world.key)).raise_for_status()
    (await world.call("admin", "DELETE", "/entities/{new}")).raise_for_status()

    every = ["created", "updated", "updated", "updated", "deleted"]
    expected = {"admin": every, "p1": every, "p2": [], "p3": [], "p4": []}
    assert await _received(subscribers, "data_entity", entity_id) == expected


@pytest.mark.parametrize("header", ["p3", None], ids=["from_the_header", "from_the_permissions_entry"])
async def test_an_entity_created_by_ensure_reaches_the_readers_of_its_project(world, subscribers, header) -> None:
    body = _ensure_body(f"id:{uuid4()}", metadata=[] if header else [world.permissions("p3")])
    response = await world.call("admin", "POST", "/entities/ensure", header, json=body)
    response.raise_for_status()

    received = await _received(subscribers, "data_entity", response.json()["entity"]["id"])
    assert received == {"admin": ["created"], "p1": [], "p2": [], "p3": ["created"], "p4": []}


@pytest.mark.parametrize("deleted", ["e1", "e2"], ids=["source", "target"])
async def test_deleting_an_entity_reaches_the_readers_of_its_links_other_ends(world, subscribers, deleted) -> None:
    link = {"target_id": world.ids["e2"], "link_type": "related"}
    (await world.call("admin", "POST", "/entities/{e1}/links", json=link)).raise_for_status()
    (await world.call("admin", "DELETE", "/entities/{%s}" % deleted)).raise_for_status()

    gone = ["deleted"]
    expected = {"admin": gone, "p1": gone, "p2": gone, "p3": [], "p4": []}
    assert await _received(subscribers, "data_entity", world.ids[deleted]) == expected


async def test_a_move_reaches_the_old_and_the_new_project_and_names_neither(world, subscribers) -> None:
    (await world.call("admin", "POST", "/entities/{e1}/metadata", json=world.permissions("p2"))).raise_for_status()

    received = await _received(subscribers, "data_entity", world.ids["e1"])
    assert received == {"admin": ["updated"], "p1": ["updated"], "p2": ["updated"], "p3": [], "p4": []}
    assert [e for s in subscribers.values() for e in s.events if "projects" in e] == []


async def test_a_link_event_reaches_the_readers_of_either_end(world, subscribers) -> None:
    link = {"target_id": world.ids["e2"], "link_type": "related"}
    link_id = (await world.call("admin", "POST", "/entities/{e1}/links", json=link)).json()["id"]
    (await world.call("admin", "DELETE", f"/entities/{{e1}}/links/{link_id}")).raise_for_status()

    both = ["created", "deleted"]
    assert await _received(subscribers, "link", link_id) == {"admin": both, "p1": both, "p2": both, "p3": [], "p4": []}


async def test_a_legacy_entity_event_reaches_unscoped_admins_only_until_it_moves(world, subscribers) -> None:
    entry = {"key": world.key, "data": {"v": "edited"}}
    (await world.call("admin", "POST", "/entities/{legacy}/metadata", json=entry)).raise_for_status()
    (await world.call("admin", "POST", "/entities/{legacy}/metadata", json=world.permissions("p4"))).raise_for_status()

    received = await _received(subscribers, "data_entity", world.ids["legacy"])
    assert received == {"admin": ["updated", "updated"], "p1": [], "p2": [], "p3": [], "p4": ["updated"]}


async def test_a_schema_event_reaches_every_subscriber(world, subscribers) -> None:
    key = f"new-{uuid4().hex}"
    (await world.call("member", "POST", f"/metadata/keys/{key}", json={"type": "object"})).raise_for_status()

    assert await _received(subscribers, "metadata_key", key) == {name: ["created"] for name in subscribers}
