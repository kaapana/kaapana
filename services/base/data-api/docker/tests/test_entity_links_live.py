"""Paged link listing and link counts against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API::

    DATA_API_LIVE_URL=http://localhost:8093/v1 python -m pytest tests/test_entity_links_live.py -q
"""

from __future__ import annotations

import base64
import os
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live link tests")


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(base_url=LIVE_URL, timeout=30.0) as c:
        yield c


async def _entity(client: httpx.AsyncClient) -> str:
    resp = await client.post("/entities", json={})
    resp.raise_for_status()
    return resp.json()["id"]


async def _link(client: httpx.AsyncClient, source: str, target: str, link_type: str) -> None:
    resp = await client.post(f"/entities/{source}/links", json={"target_id": target, "link_type": link_type})
    resp.raise_for_status()


@pytest_asyncio.fixture
async def hub(client):
    """A hub with 4 'contains' and 2 'related' outgoing links, 2 'contains' and 1 'related' incoming."""
    hub = await _entity(client)
    members = [await _entity(client) for _ in range(4)]
    related = [await _entity(client) for _ in range(2)]
    parents = [await _entity(client) for _ in range(2)]
    referrer = await _entity(client)
    for target in members:
        await _link(client, hub, target, "contains")
    for target in related:
        await _link(client, hub, target, "related")
    for source in parents:
        await _link(client, source, hub, "contains")
    await _link(client, referrer, hub, "related")
    return {"id": hub, "members": members, "related": related, "parents": parents, "referrer": referrer}


async def _all_pages(client, entity_id: str, cursor: str | None = None, **params) -> list[dict]:
    items = []
    for _ in range(50):
        query = {**params, "limit": 2, **({"cursor": cursor} if cursor else {})}
        resp = await client.get(f"/entities/{entity_id}/links", params=query)
        resp.raise_for_status()
        page = resp.json()
        items += page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            return items
    raise AssertionError("paging never ended: a cursor does not advance")


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["outgoing", "incoming"])
async def test_pages_cover_every_link_once_in_type_then_peer_order(client, hub, direction: str) -> None:
    links = await _all_pages(client, hub["id"], direction=direction)

    own, peer = ("source_id", "target_id") if direction == "outgoing" else ("target_id", "source_id")
    keys = [(link["link_type"], link[peer]) for link in links]
    expected = {
        "outgoing": [("contains", m) for m in hub["members"]] + [("related", r) for r in hub["related"]],
        "incoming": [("contains", p) for p in hub["parents"]] + [("related", hub["referrer"])],
    }[direction]
    assert keys == sorted(expected)
    assert {link[own] for link in links} == {hub["id"]}
    whole = await client.get(f"/entities/{hub['id']}/links", params={"direction": direction, "limit": len(links)})
    assert whole.json() == {"items": links, "next_cursor": None}


@pytest.mark.asyncio
async def test_filters_by_type_and_peer(client, hub) -> None:
    contains = await _all_pages(client, hub["id"], direction="outgoing", link_type=" Contains ")
    one = await _all_pages(client, hub["id"], direction="outgoing", link_type="contains", peer_id=hub["members"][0])
    parent = await _all_pages(client, hub["id"], direction="incoming", peer_id=hub["parents"][1])

    assert {link["target_id"] for link in contains} == set(hub["members"])
    assert [link["target_id"] for link in one] == [hub["members"][0]]
    assert [(link["source_id"], link["link_type"]) for link in parent] == [(hub["parents"][1], "contains")]


@pytest.mark.asyncio
async def test_counts_per_type_and_direction(client, hub) -> None:
    counts = (await client.get(f"/entities/{hub['id']}/links/counts")).json()
    assert counts == {"outgoing": {"contains": 4, "related": 2}, "incoming": {"contains": 2, "related": 1}}


@pytest.mark.asyncio
async def test_entity_without_links_has_empty_page_and_counts(client) -> None:
    lonely = await _entity(client)
    page = (await client.get(f"/entities/{lonely}/links", params={"direction": "incoming"})).json()
    counts = (await client.get(f"/entities/{lonely}/links/counts")).json()
    assert page == {"items": [], "next_cursor": None}
    assert counts == {"outgoing": {}, "incoming": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/links?direction=outgoing", "/links/counts"])
async def test_unknown_entity_is_404(client, path: str) -> None:
    resp = await client.get(f"/entities/{uuid4()}{path}")
    assert (resp.status_code, resp.json()["detail"]) == (404, "Entity not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"direction": "both"}])
async def test_direction_is_required(client, hub, params: dict) -> None:
    assert (await client.get(f"/entities/{hub['id']}/links", params=params)).status_code == 422


@pytest.mark.asyncio
async def test_walk_continues_after_the_cursor_link_is_deleted(client, hub) -> None:
    expected = sorted([("contains", m) for m in hub["members"]] + [("related", r) for r in hub["related"]])
    first = (await client.get(f"/entities/{hub['id']}/links", params={"direction": "outgoing", "limit": 3})).json()
    (await client.delete(f"/entities/{hub['id']}/links/{first['items'][-1]['id']}")).raise_for_status()

    rest = await _all_pages(client, hub["id"], cursor=first["next_cursor"], direction="outgoing")

    assert [(link["link_type"], link["target_id"]) for link in rest] == expected[3:]


@pytest.mark.asyncio
async def test_cursor_is_a_position_that_other_filters_continue_from(client, hub) -> None:
    contains = (await client.get(f"/entities/{hub['id']}/links", params={"direction": "outgoing", "limit": 4})).json()
    after_contains = {"direction": "outgoing", "cursor": contains["next_cursor"]}

    related = await client.get(f"/entities/{hub['id']}/links", params={**after_contains, "link_type": "related"})
    more_contains = await client.get(f"/entities/{hub['id']}/links", params={**after_contains, "link_type": "contains"})

    assert {link["target_id"] for link in related.json()["items"]} == set(hub["related"])
    assert more_contains.json() == {"items": [], "next_cursor": None}


@pytest.mark.asyncio
async def test_no_entity_answer_carries_links(client, hub) -> None:
    before = await _entity(client)
    linked = await _entity(client)
    await _link(client, linked, hub["id"], "related")
    await _link(client, hub["members"][0], linked, "related")
    by_id = {"type": "filter", "field": "id", "op": "eq", "value": linked}
    identifier = f"test:{uuid4()}"
    fresh = {
        "where": {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier},
        "entity": {"alternative_identifiers": [identifier]},
    }
    path = f"/entities/{linked}"
    coordinate = {"type": "url", "url": "https://example.org/scan"}
    dataset = {"key": "dataset", "data": {"name": "x"}}

    answers = {
        "create": (await client.post("/entities", json={})).json(),
        "ensure, created": (await client.post("/entities/ensure", json=fresh)).json()["entity"],
        "ensure, found": (await client.post("/entities/ensure", json={"where": by_id, "entity": {}})).json()["entity"],
        "get": (await client.get(path)).json(),
        "records": (await client.get("/entities/records", params={"cursor": before, "limit": 1})).json()["items"][0],
        "query": (await client.post("/entities/query", json={"where": by_id})).json()["results"][0],
        "attach metadata": (await client.post(f"{path}/metadata", json=dataset)).json(),
        "upload artifact": (await client.post(f"{path}/metadata/dataset/artifacts/a", files={"file": b"x"})).json(),
        "delete metadata": (await client.delete(f"{path}/metadata/dataset")).json(),
        "add storage": (await client.post(f"{path}/storage-coordinates", json=coordinate)).json(),
        "remove storage": (await client.delete(f"{path}/storage-coordinates", params={"index": 0})).json(),
    }

    assert {label: sorted(body.keys() & {"outgoing_links", "incoming_links"}) for label, body in answers.items()} == {
        label: [] for label in answers
    }
    assert {label for label, body in answers.items() if body["id"] == linked} == set(answers) - {
        "create",
        "ensure, created",
    }


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cursor",
    [
        "%%%",
        str(uuid4()),
        _b64(b"not json"),
        _b64(b'["contains"]'),
        _b64(b'[1, "00000000-0000-0000-0000-000000000000"]'),
        _b64(b'["contains", "not-a-uuid"]'),
        _b64(b'["a\\u0000b", "00000000-0000-0000-0000-000000000000"]'),
    ],
)
async def test_malformed_cursor_is_400(client, hub, cursor: str) -> None:
    resp = await client.get(f"/entities/{hub['id']}/links", params={"direction": "outgoing", "cursor": cursor})
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("Invalid cursor")
