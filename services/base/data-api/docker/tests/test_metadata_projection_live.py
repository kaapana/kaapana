"""``metadata_keys`` on ``GET /entities/{id}`` and ``POST /entities/query`` against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API backed by real
Postgres, e.g.::

    DATA_API_LIVE_URL=http://localhost:8093/v1 python -m pytest tests/test_metadata_projection_live.py -q
"""

from __future__ import annotations

import os

import httpx
import pytest
import pytest_asyncio
import tokens

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live metadata projection tests")

_KEY = "projection-test"


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        base_url=LIVE_URL, headers=tokens.admin_headers(tokens.TEST_PROJECT), timeout=30.0
    ) as c:
        (await c.post(f"/metadata/keys/{_KEY}", json={"type": "object"})).raise_for_status()
        yield c


@pytest_asyncio.fixture
async def entity_id(client) -> str:
    """An entity with a ``permissions`` entry and a ``projection-test`` entry."""
    metadata = [
        {"key": "permissions", "data": {"project": tokens.TEST_PROJECT, "owner": None}},
        {"key": _KEY, "data": {}},
    ]
    created = await client.post("/entities", json={"metadata": metadata})
    created.raise_for_status()
    return created.json()["id"]


def _keys(entity: dict) -> list[str]:
    return [entry["key"] for entry in entity["metadata"]]


@pytest.mark.asyncio
async def test_get_returns_the_entries_of_the_repeated_parameter(client, entity_id) -> None:
    async def get(params: dict | None = None) -> list[str]:
        response = await client.get(f"/entities/{entity_id}", params=params)
        response.raise_for_status()
        return _keys(response.json())

    assert await get() == ["permissions", _KEY]
    assert await get({"metadata_keys": ["permissions"]}) == ["permissions"]
    assert await get({"metadata_keys": ["permissions", _KEY]}) == ["permissions", _KEY]
    assert await get({"metadata_keys": ["permissions", "unknown"]}) == ["permissions"]
    # What DataClient sends for []: httpx drops an empty list, and no key is empty.
    assert await get({"metadata_keys": [""]}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projection, expected",
    [
        ({}, ["permissions", _KEY]),
        ({"metadata_keys": None}, ["permissions", _KEY]),
        ({"metadata_keys": []}, []),
        ({"metadata_keys": ["permissions"]}, ["permissions"]),
        ({"metadata_keys": ["unknown"]}, []),
    ],
    ids=["omitted", "null", "empty", "permissions", "unknown"],
)
async def test_query_returns_the_entries_of_the_given_keys(client, entity_id, projection: dict, expected) -> None:
    where = {"type": "filter", "field": "id", "op": "in", "value": [entity_id]}

    response = await client.post("/entities/query", json={"where": where, **projection})

    response.raise_for_status()
    (result,) = response.json()["results"]
    assert _keys(result) == expected


@pytest.mark.asyncio
async def test_keys_longer_than_any_metadata_key_are_422(client, entity_id) -> None:
    where = {"type": "filter", "field": "id", "op": "eq", "value": entity_id}

    for length, status in [(255, 200), (256, 422)]:
        get = await client.get(f"/entities/{entity_id}", params={"metadata_keys": ["k" * length]})
        query = await client.post("/entities/query", json={"where": where, "metadata_keys": ["k" * length]})
        assert (get.status_code, query.status_code) == (status, status)
