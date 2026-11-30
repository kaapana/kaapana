"""Change events reach the WebSocket clients of every server process, exactly once.

Starts two single-worker servers on one database, as the chart's uvicorn workers (or two
replicas) run. Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres
with the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
import tokens
import websockets

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
APP_DIR = Path(__file__).resolve().parents[1]
# Carried by every entity and metadata key these tests create, so the fixture can remove them again.
MARK = f"test-event-relay-{uuid4().hex[:12]}"

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the event relay tests",
)


@dataclass
class _Server:
    url: str
    log: Path
    process: subprocess.Popen
    relay_pid: int = 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _until(condition: Callable[[], object], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


async def _relay_pids(db: asyncpg.Connection) -> set[int]:
    # Sessions that finished their LISTEN or got past it: SQLAlchemy's first-connect statements come
    # before it. Other databases may have data-apis too.
    rows = await db.fetch(
        "SELECT pid FROM pg_stat_activity"
        " WHERE application_name = 'data-api-events' AND datname = current_database()"
        " AND (query LIKE 'LISTEN %' AND state = 'idle' OR query = 'SELECT 1' OR query LIKE 'SELECT pg_notify(%')"
    )
    return {row["pid"] for row in rows}


def _launch(directory: Path, openid_config_url: str) -> _Server:
    directory.mkdir()
    port = _free_port()
    log = directory / "server.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=APP_DIR,
            env={
                **os.environ,
                "DATABASE_URL": DB_URL,
                "ARTIFACTS_DIR": str(directory),
                "OPENID_CONFIG_URL": openid_config_url,
            },
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    return _Server(f"http://127.0.0.1:{port}", log, process)


async def _wait_until_ready(db: asyncpg.Connection, server: _Server, known_relays: set[int]) -> None:
    """Waits until the server serves and its relay listens, so its session is known."""
    deadline = time.monotonic() + 30
    async with httpx.AsyncClient(base_url=server.url, trust_env=False) as client:
        while True:
            alive = server.process.poll() is None
            assert alive and time.monotonic() < deadline, f"no health or relay:\n{server.log.read_text()}"
            new = await _relay_pids(db) - known_relays
            try:
                healthy = (await client.get("/v1/health")).status_code == 200
            except httpx.TransportError:
                healthy = False
            if healthy and new:
                (server.relay_pid,) = new
                return
            await asyncio.sleep(0.1)


@pytest_asyncio.fixture
async def db():
    connection = await asyncpg.connect(DB_URL)
    try:
        yield connection
    finally:
        await connection.close()


@pytest_asyncio.fixture
async def servers(db, tmp_path, openid_provider):
    started: list[_Server] = []
    try:
        # One at a time, so each relay session is known by its pid.
        known = await _relay_pids(db)
        for name in ("a", "b"):
            started.append(_launch(tmp_path / name, openid_provider))
            await _wait_until_ready(db, started[-1], known)
            known.add(started[-1].relay_pid)
        yield started
    finally:
        for server in started:
            server.process.terminate()
        for server in started:
            try:
                server.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.process.kill()
                server.process.wait()
        await db.execute("DELETE FROM data_entities WHERE $1 = ANY(alternative_identifiers)", MARK)
        await db.execute("DELETE FROM metadata_schemas WHERE key LIKE $1", f"{MARK}%")


class _Subscriber:
    def __init__(self, server: _Server, headers: dict[str, str] | None = None) -> None:
        self.url = server.url.replace("http://", "ws://") + "/v1/ws/events"
        self.headers = headers or tokens.admin_headers()
        self.events: list[dict] = []
        self.closed = asyncio.Event()

    async def __aenter__(self) -> _Subscriber:
        self._ws = await websockets.connect(self.url, proxy=None, open_timeout=10, additional_headers=self.headers)
        self._task = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                payload = json.loads(raw)
                self.events.extend(payload["batch"] if "batch" in payload else [payload])
        except websockets.ConnectionClosed:
            pass
        finally:
            self.closed.set()

    async def __aexit__(self, *exc) -> None:
        self._task.cancel()
        await self._ws.close()

    def count(self, resource: str, field: str, value: str) -> int:
        return sum(1 for e in self.events if e["resource"] == resource and e["data"].get(field) == value)

    def created(self, entity_id: str) -> int:
        return self.count("data_entity", "id", entity_id)


async def _post(server: _Server, path: str, body: dict, project: str = tokens.TEST_PROJECT) -> httpx.Response:
    async with httpx.AsyncClient(base_url=server.url, trust_env=False, headers=tokens.admin_headers(project)) as client:
        return await client.post(f"/v1{path}", json=body)


async def _create(server: _Server, entity_id: str | None = None, project: str = tokens.TEST_PROJECT) -> str:
    entity_id = entity_id or str(uuid4())
    response = await _post(server, "/entities", {"id": entity_id, "alternative_identifiers": [MARK]}, project)
    response.raise_for_status()
    return entity_id


async def _crosses(writer: _Server, subscriber: _Subscriber) -> bool:
    """Writes through one server until an event reaches a client of the other, for up to 10 s.

    The first writes can go out before the subscriber's socket has joined the bus."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        entity_id = await _create(writer)
        for _ in range(10):
            await asyncio.sleep(0.1)
            if subscriber.created(entity_id):
                return True
    return False


@pytest.mark.asyncio
async def test_events_reach_the_clients_of_every_process_exactly_once(servers) -> None:
    a, b = servers
    async with asyncio.timeout(60), _Subscriber(a) as on_a, _Subscriber(b) as on_b:
        assert await _crosses(a, on_b) and await _crosses(b, on_a)

        ids = [await _create(a), await _create(b)]
        burst = await asyncio.gather(*(_create(server) for server in (a, b) * 20))
        # Published before its commit fails, the event of a rejected write would reach the clients.
        assert (await _post(b, "/entities", {"id": ids[0]})).status_code == 409
        # Through b, so it arrives after anything b published before.
        last = await _create(b)
        await _until(lambda: on_a.created(last) and on_b.created(last))

        for subscriber in (on_a, on_b):
            assert [subscriber.created(entity_id) for entity_id in ids + burst] == [1] * 42


@pytest.mark.asyncio
async def test_a_subscriber_gets_the_events_of_the_projects_it_reads_from_every_process(servers) -> None:
    a, b = servers
    reader = tokens.headers(tokens.token("reader", read=[tokens.TEST_PROJECT]))
    async with asyncio.timeout(60), _Subscriber(b, reader) as reading, _Subscriber(a) as on_a, _Subscriber(b) as on_b:
        assert await _crosses(a, on_b) and await _crosses(b, on_a)

        readable = [await _create(a), await _create(b)]
        other = [await _create(server, project=str(uuid4())) for server in (a, b)]
        last = await _create(a)
        await _until(lambda: reading.created(last) and all(on_b.created(entity_id) for entity_id in other))

        assert [reading.created(entity_id) for entity_id in readable + other] == [1, 1, 0, 0]


@pytest.mark.asyncio
async def test_a_lost_relay_connection_closes_only_its_own_clients_when_nothing_was_lost(servers, db) -> None:
    a, b = servers
    async with asyncio.timeout(60):
        async with _Subscriber(a) as on_a, _Subscriber(b) as on_b:
            assert await _crosses(a, on_b) and await _crosses(b, on_a)
            before = await _relay_pids(db)

            assert await db.fetchval("SELECT pg_terminate_backend($1)", a.relay_pid)

            # Noticed at once, not at the next idle ping; a's clients may have missed b's events.
            await asyncio.wait_for(on_a.closed.wait(), 5)
            await asyncio.sleep(1)
            assert not on_b.closed.is_set()

        after = await _relay_pids(db)
        new = after - before
        assert len(new) == 1 and after == (before - {a.relay_pid}) | new
        async with _Subscriber(a) as on_a, _Subscriber(b) as on_b:
            assert await _crosses(b, on_a) and await _crosses(a, on_b)


@pytest.mark.asyncio
async def test_events_a_relay_could_not_publish_are_dropped_not_sent_late(servers, db) -> None:
    a, b = servers
    async with asyncio.timeout(60), _Subscriber(a) as on_a, _Subscriber(b) as on_b:
        assert await _crosses(a, on_b) and await _crosses(b, on_a)

        assert await db.fetchval("SELECT pg_terminate_backend($1)", a.relay_pid)
        await _until(lambda: "no usable database connection" in a.log.read_text())
        dropped = await _create(a)
        await asyncio.wait_for(on_a.closed.wait(), 5)
        last = await _create(a)
        await _until(lambda: on_b.created(last))

        # b's clients miss it and are not told: an accepted limit.
        assert on_b.created(dropped) == 0 and not on_b.closed.is_set()


@pytest.mark.asyncio
async def test_a_server_stops_at_once_and_ends_its_relay_session(servers, db) -> None:
    a, _ = servers
    started = time.monotonic()
    a.process.terminate()

    await asyncio.to_thread(a.process.wait, 5)

    assert time.monotonic() - started < 3
    assert a.relay_pid not in await _relay_pids(db)


@pytest.mark.asyncio
async def test_an_event_too_large_to_relay_reaches_only_the_local_clients(servers) -> None:
    a, b = servers
    key = f"{MARK}-large"
    async with asyncio.timeout(60), _Subscriber(a) as on_a, _Subscriber(b) as on_b:
        assert await _crosses(a, on_b) and await _crosses(b, on_a)

        response = await _post(a, f"/metadata/keys/{key}", {"type": "object", "description": "x" * 8000})
        response.raise_for_status()
        last = await _create(a)
        await _until(lambda: on_a.created(last) and on_b.created(last))

        assert (on_a.count("metadata_key", "key", key), on_b.count("metadata_key", "key", key)) == (1, 0)
        assert "too large to relay" in a.log.read_text()
