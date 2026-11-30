"""Link creation status codes against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API. The delete-race
case also needs ``DATA_API_TEST_DATABASE_URL`` pointing at the same database::

    DATA_API_LIVE_URL=http://localhost:8093/v1 \\
    DATA_API_TEST_DATABASE_URL=postgresql://kaapanauser:kaapanapassword@localhost:5433/kaapanauser \\
        python -m pytest tests/test_links_live.py -q
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import tokens
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")
DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live link tests")


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        base_url=LIVE_URL, headers=tokens.admin_headers(tokens.TEST_PROJECT), timeout=30.0
    ) as c:
        yield c


async def _entity(client: httpx.AsyncClient) -> str:
    entity_id = str(uuid4())
    (await client.post("/entities", json={"id": entity_id})).raise_for_status()
    return entity_id


@pytest.mark.asyncio
@pytest.mark.parametrize("link_type", ["related", "contains"])
async def test_self_link_is_400_even_for_unknown_entity(client, link_type: str) -> None:
    unknown = str(uuid4())
    resp = await client.post(f"/entities/{unknown}/links", json={"target_id": unknown, "link_type": link_type})
    assert (resp.status_code, resp.json()["detail"]) == (400, "Entity cannot link to itself")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["source", "target"])
@pytest.mark.parametrize("link_type", ["related", "contains"])
async def test_missing_endpoint_is_404(client, missing: str, link_type: str) -> None:
    existing, unknown = await _entity(client), str(uuid4())
    source, target = (unknown, existing) if missing == "source" else (existing, unknown)
    resp = await client.post(f"/entities/{source}/links", json={"target_id": target, "link_type": link_type})
    assert (resp.status_code, resp.json()["detail"]) == (404, "Entity not found")


@pytest.mark.asyncio
async def test_duplicate_link_is_409(client) -> None:
    source, target = await _entity(client), await _entity(client)
    body = {"target_id": target, "link_type": "contains"}
    (await client.post(f"/entities/{source}/links", json=body)).raise_for_status()
    resp = await client.post(f"/entities/{source}/links", json=body)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "A link with this source, target, and type already exists"


@pytest.mark.asyncio
@pytest.mark.skipif(not DB_URL, reason="set DATA_API_TEST_DATABASE_URL to hold the target's delete open")
async def test_target_deleted_while_linking_is_404_not_409(client) -> None:
    source, target = await _entity(client), await _entity(client)
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            deleted = await conn.execute(text("DELETE FROM data_entities WHERE id = :id"), {"id": target})
            if deleted.rowcount != 1:
                pytest.skip("DATA_API_TEST_DATABASE_URL is not the live API's database")
            # The link insert's FK check now waits on the uncommitted delete.
            pending = asyncio.create_task(
                client.post(f"/entities/{source}/links", json={"target_id": target, "link_type": "related"})
            )
            await asyncio.sleep(0.5)
            assert not pending.done()
            await transaction.commit()
        resp = await pending
    finally:
        await engine.dispose()
    assert resp.status_code == 404
