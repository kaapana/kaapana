"""Concurrent writers of one entity's metadata entries and artifacts against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API backed by real
Postgres, e.g.::

    DATA_API_LIVE_URL=http://localhost:8093/v1 python -m pytest tests/test_artifact_writes_live.py -q
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
import tokens

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live artifact write tests")

# More than one worker's database connections (5 + 10 overflow) for one entity.
WRITERS = 80


@pytest.mark.asyncio
async def test_concurrent_writers_of_one_entity_neither_fail_nor_conflict() -> None:
    key, entity = f"t-{uuid4().hex[:8]}", str(uuid4())
    async with httpx.AsyncClient(
        base_url=LIVE_URL, headers=tokens.admin_headers(tokens.TEST_PROJECT), timeout=120.0
    ) as client:
        (await client.post(f"/metadata/keys/{key}", json={"type": "object"})).raise_for_status()
        (await client.post("/entities", json={"id": entity})).raise_for_status()
        entry_url = f"/entities/{entity}/metadata"

        def write(i: int):
            upload = f"{entry_url}/{key}/artifacts/a{i % 3}"
            return [
                lambda: client.post(upload, files={"file": ("f", upload.encode())}),
                lambda: client.post(entry_url, json={"key": key, "data": {"i": i}, "artifacts": [{"id": "a0"}]}),
                lambda: client.post(entry_url, json={"key": key, "data": {"i": i}}),
                lambda: client.delete(f"{entry_url}/{key}"),
            ][i % 4]()

        statuses = [r.status_code for r in await asyncio.gather(*(write(i) for i in range(WRITERS)))]
        deletes = statuses[3::4]
        writes = [status for i, status in enumerate(statuses) if i % 4 != 3]
        entries = (await client.get(f"/entities/{entity}")).json()["metadata"]
        # Only an upload lists a1 or a2; a replace may list a0 without one.
        uploaded = [a["id"] for m in entries if m["key"] == key for a in m["artifacts"] if a["id"] != "a0"]
        downloads = {a: (await client.get(f"{entry_url}/{key}/artifacts/{a}")).content for a in uploaded}

        (await client.delete(f"/entities/{entity}")).raise_for_status()
        (await client.delete(f"/metadata/keys/{key}")).raise_for_status()

    # An entry delete finds no entry when another delete or no write came first.
    assert set(deletes) <= {200, 404}, deletes
    assert writes == [200] * len(writes), writes
    assert downloads == {a: f"{entry_url}/{key}/artifacts/{a}".encode() for a in uploaded}
