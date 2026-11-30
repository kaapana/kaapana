from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from typing import Any, Dict
from uuid import UUID

import asyncpg
from app.models.events import EventMessage, EventResource
from fastapi import WebSocket
from sqlalchemy import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

_QUEUE_MAXSIZE = 512
_BATCH_MAX_EVENTS = 25
_BATCH_FLUSH_INTERVAL = 0.01  # seconds

# A WebSocket lives in one server process (uvicorn worker or replica), so events reach the other
# processes through Postgres: each LISTENs on this channel and NOTIFYs its own events once the write
# has committed. A NOTIFY inside the writing transaction would serialise all commits.
_RELAY_CHANNEL = "data_api_events"
# Postgres refuses a NOTIFY payload of 8000 bytes or more.
_NOTIFY_MAX_BYTES = 7999
# An idle relay pings this often, so a connection that died silently is noticed.
_RELAY_PING_INTERVAL = 30.0  # seconds
_RELAY_TIMEOUT = 10.0  # seconds, for connecting and for each statement
_RELAY_RETRY_MIN = 1.0  # seconds
_RELAY_RETRY_MAX = 10.0  # seconds
_CONNECTION_ERRORS = (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, DBAPIError)


class _ConnectionState:
    def __init__(self, websocket: WebSocket, scope: frozenset[UUID] | None) -> None:
        self.websocket = websocket
        # Text, as events carry projects; None: an unscoped admin, who also gets legacy entities' events.
        self.scope = None if scope is None else frozenset(str(project) for project in scope)
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self.sender_task: asyncio.Task[None] | None = None
        self.dropped = False


class EventBus:
    """Broadcast channel for lightweight frontend updates, relayed between server processes.

    Each subscriber gets the events its read scope allows (see ``EventMessage``)."""

    def __init__(self) -> None:
        self._connections: dict[WebSocket, _ConnectionState] = {}
        self._lock = asyncio.Lock()
        # Encoded events for the other processes; None while no relay runs (tests, scripts).
        self._outbox: deque[str] | None = None
        self._relay_wakeup = asyncio.Event()
        # False while the relay has no connection: events then reach only this process's clients.
        self._publishing = False
        self._dropping = False

    async def connect(self, websocket: WebSocket, scope: frozenset[UUID] | None) -> None:
        """``scope``: the projects whose events the subscriber may read; None: all."""
        await websocket.accept()
        state = _ConnectionState(websocket, scope)
        state.sender_task = asyncio.create_task(self._connection_worker(state))
        async with self._lock:
            self._connections[websocket] = state

    async def disconnect(self, websocket: WebSocket, code: int = 1000) -> None:
        async with self._lock:
            state = self._connections.pop(websocket, None)

        if state is None:
            return

        task = state.sender_task
        if task and asyncio.current_task() is not task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:  # pragma: no cover - task already shutting down
                pass

        try:
            await websocket.close(code)
        except Exception:  # pragma: no cover - best effort
            logger.debug("Websocket already closed", exc_info=True)

    async def broadcast(self, event: EventMessage | Dict[str, Any]) -> None:
        payload = event.model_dump(mode="json") if isinstance(event, EventMessage) else dict(event)
        self._deliver(payload)
        if self._outbox is None:
            return
        encoded = json.dumps(payload)
        # json.dumps escapes non-ASCII characters, so the length of its output is its size in bytes.
        if len(encoded) + 2 > _NOTIFY_MAX_BYTES:
            data = payload.get("data", {})
            logger.warning(
                "Event %s %s %s of %d bytes is too large to relay; only this process's clients get it",
                payload.get("resource"),
                payload.get("action"),
                data.get("id", data.get("key")),
                len(encoded),
            )
        elif self._publishing:
            self._outbox.append(encoded)
            self._relay_wakeup.set()
        else:
            # The other processes' clients miss it and are not closed: an accepted limit.
            self._drop()

    def _deliver(self, payload: dict[str, Any]) -> None:
        projects = payload.get("projects", [])
        everyone = payload.get("resource") == EventResource.METADATA_KEY
        # Readers of the project a moved entity left must not learn where it went.
        event = {key: value for key, value in payload.items() if key != "projects"}
        for state in list(self._connections.values()):
            if not everyone and state.scope is not None and state.scope.isdisjoint(projects):
                continue
            try:
                state.queue.put_nowait(event)
            except asyncio.QueueFull:
                if not state.dropped:
                    state.dropped = True
                    logger.warning("Dropping slow websocket subscriber (queue full)")
                    asyncio.create_task(self.disconnect(state.websocket))

    def _close_clients(self) -> None:
        for websocket in list(self._connections):
            asyncio.create_task(self.disconnect(websocket))

    def _drop(self, refused: Exception | None = None) -> None:
        if not self._dropping:
            if refused is None:
                logger.warning(
                    "Event relay cannot publish; the other processes miss this one's events until it is back"
                )
            else:
                logger.warning(
                    "The database refused the event relay's NOTIFY (%r); the other processes miss events", refused
                )
        self._dropping = True

    async def run_relay(self, url: URL) -> None:
        """Exchange events with the other server processes until cancelled, reconnecting with backoff.

        Events that cannot be published are dropped, not queued or retried; only a batch a stalled
        database backend already holds can still go out late. Once the relay listens again, this process
        closes its clients, which may have missed the others' events, so they resync."""
        # Opened like the app's pool connections for this URL, with a connect timeout and a name; no pool.
        engine = create_async_engine(
            url,
            poolclass=NullPool,
            connect_args={"timeout": _RELAY_TIMEOUT, "server_settings": {"application_name": "data-api-events"}},
        )
        self._outbox = deque()
        delay = _RELAY_RETRY_MIN
        failed = False
        while True:
            try:
                async with engine.connect() as connection:
                    conn = (await connection.get_raw_connection()).driver_connection
                    try:
                        await self._listen(conn, recovered=failed)
                        delay = _RELAY_RETRY_MIN
                        failed = False
                        await self._publish(conn)
                    finally:
                        # Also at shutdown: closing gracefully would wait on an unresponsive database.
                        conn.terminate()
                        self._stop_publishing()
            except _CONNECTION_ERRORS as exc:
                logger.warning("Event relay has no usable database connection (%r); retrying in %g s", exc, delay)
            except Exception:
                logger.exception("Event relay failed; retrying in %g s", delay)
            failed = True
            await asyncio.sleep(delay)
            delay = min(2 * delay, _RELAY_RETRY_MAX)

    async def _listen(self, conn: asyncpg.Connection, recovered: bool) -> None:
        conn.add_termination_listener(lambda _conn: self._relay_wakeup.set())
        await conn.add_listener(_RELAY_CHANNEL, self._receive)
        self._publishing = True
        self._dropping = False
        # Nothing listened for this process until now, so its clients may have missed events.
        closed = len(self._connections)
        self._close_clients()
        if recovered:
            # As loud as the failure it ends: without a logging config, only warnings are shown.
            logger.warning("Event relay listening again; closed %d clients so they resync", closed)
        else:
            logger.info("Event relay listening")

    def _stop_publishing(self) -> None:
        self._publishing = False
        if self._outbox:
            self._outbox.clear()
            self._drop()

    async def _publish(self, conn: asyncpg.Connection) -> None:
        while True:
            self._relay_wakeup.clear()
            if not self._outbox:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._relay_wakeup.wait(), _RELAY_PING_INTERVAL)
            events = self._take_events()
            if not events:
                # Idle, or woken by a closed connection: either way this raises if it is gone.
                await conn.execute("SELECT 1", timeout=_RELAY_TIMEOUT)
                continue
            try:
                payload = f"[{','.join(events)}]"
                await conn.execute("SELECT pg_notify($1, $2)", _RELAY_CHANNEL, payload, timeout=_RELAY_TIMEOUT)
            except asyncpg.PostgresError as exc:
                if conn.is_closed():
                    self._drop()
                    raise
                # Refused on a working connection (a permission, a full notify queue): only this batch
                # is lost, so the connection and the clients stay.
                self._drop(refused=exc)
                continue
            except BaseException:
                # Not retried or queued; a stalled backend that already holds it may still send it late.
                self._drop()
                raise
            self._dropping = False

    def _take_events(self) -> list[str]:
        """Pops the queued events that fit one NOTIFY payload, a JSON array, in order."""
        events: list[str] = []
        size = 1  # "[", then each event adds its length and a "," or the "]"
        while self._outbox and size + len(self._outbox[0]) + 1 <= _NOTIFY_MAX_BYTES:
            event = self._outbox.popleft()
            events.append(event)
            size += len(event) + 1
        return events

    def _receive(self, conn: asyncpg.Connection, pid: int, channel: str, payload: str) -> None:
        # This process delivered its own events when it published them.
        if pid == conn.get_server_pid():
            return
        # Anyone who can connect to the database can NOTIFY here: only well-formed events get through.
        try:
            message = json.loads(payload)
            if not isinstance(message, list):
                raise ValueError("not a list of events")
            events = [EventMessage.model_validate(item).model_dump(mode="json") for item in message]
        except (ValueError, RecursionError):
            logger.warning("Ignoring a notification on %s that data-api did not send: %.100r", channel, payload)
            return
        for event in events:
            self._deliver(event)

    async def _connection_worker(self, state: _ConnectionState) -> None:
        websocket = state.websocket
        try:
            while True:
                first_event = await state.queue.get()
                batch = await self._gather_batch(state.queue, first_event)
                message = self._encode_batch(batch)
                await websocket.send_text(message)
        except asyncio.CancelledError:  # pragma: no cover - cooperative shutdown
            raise
        except Exception:
            logger.warning("Websocket send failed; disconnecting client", exc_info=True)
        finally:
            await self.disconnect(websocket)

    async def _gather_batch(
        self,
        queue: asyncio.Queue[dict[str, Any]],
        first_event: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if _BATCH_MAX_EVENTS <= 1:
            return [first_event]

        batch = [first_event]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BATCH_FLUSH_INTERVAL

        while len(batch) < _BATCH_MAX_EVENTS:
            timeout = deadline - loop.time()
            if timeout <= 0:
                break
            try:
                next_event = await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                break
            else:
                batch.append(next_event)

        return batch

    @staticmethod
    def _encode_batch(batch: list[dict[str, Any]]) -> str:
        if len(batch) == 1:
            payload: dict[str, Any] | dict[str, Any | list[dict[str, Any]]] = batch[0]
        else:
            payload = {"batch": batch}
        return json.dumps(payload)


_event_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    global _event_bus
    if _event_bus is None:
        _event_bus = EventBus()
    return _event_bus
