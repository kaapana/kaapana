"""The event bus without a database: who gets which event, and the relay's payload packing, outages, reconnects,
shutdown and what it accepts."""

import asyncio
import json
import logging
import time
from collections import deque
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import pytest
from app.models.events import EventAction, EventMessage, EventResource
from app.services import event_bus
from app.services.event_bus import EventBus

# Postgres refuses a NOTIFY payload of 8000 bytes or more.
LIMIT = 7999
P1 = "00000000-0000-4000-8000-000000000001"
P2 = "00000000-0000-4000-8000-000000000002"


def _relaying_bus() -> EventBus:
    bus = EventBus()
    bus._outbox = deque()
    bus._publishing = True
    return bus


def _event(index: int, text: str) -> dict:
    return {"resource": "link", "action": "created", "data": {"id": str(index), "text": text}}


def _encoded(index: int, length: int) -> str:
    """An encoded event of exactly ``length`` bytes."""
    encoded = json.dumps(_event(index, "x" * (length - len(json.dumps(_event(index, ""))))))
    assert len(encoded) == length
    return encoded


def _payloads(bus: EventBus) -> list[str]:
    payloads = []
    while events := bus._take_events():
        payloads.append(f"[{','.join(events)}]")
    return payloads


class _Socket:
    """A WebSocket client of this process."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.closed = False

    async def accept(self) -> None:
        pass

    async def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.events.extend(payload["batch"] if "batch" in payload else [payload])

    async def close(self, code: int = 1000) -> None:
        self.closed = True


class _Driver:
    """The relay's database connection, as far as the relay uses it."""

    def __init__(self, pid: int = 1) -> None:
        self.pid = pid
        self.sent: list[str] = []
        self.terminated = False
        self.listening = False
        self.fail_notify = False
        self.refuse_notify: Exception | None = None
        self.hang = False

    def add_termination_listener(self, callback) -> None:
        self.on_lost = callback

    async def add_listener(self, channel: str, callback) -> None:
        self.listening = True

    def get_server_pid(self) -> int:
        return self.pid

    async def execute(self, query: str, *args, timeout: float | None = None) -> None:
        if self.hang:
            # Never answers: only a timeout ends the wait.
            await asyncio.wait_for(asyncio.Event().wait(), timeout)
        if self.refuse_notify and "pg_notify" in query:
            raise self.refuse_notify
        if self.terminated or (self.fail_notify and "pg_notify" in query):
            raise ConnectionResetError
        if "pg_notify" in query:
            self.sent.append(args[1])

    def terminate(self) -> None:
        self.terminated = True

    def is_closed(self) -> bool:
        return self.terminated

    async def close(self) -> None:
        if self.hang:
            await asyncio.Event().wait()

    def lose(self) -> None:
        """The server ends the connection."""
        self.terminated = True
        self.on_lost(self)


class _Engine:
    """Hands out the given drivers, or raises the given errors, one per connect."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = deque(outcomes)
        self.connects = 0

    def connect(self):
        self.connects += 1
        outcome = self.outcomes.popleft() if self.outcomes else ConnectionRefusedError()
        return _Connection(outcome)


class _Connection:
    def __init__(self, outcome) -> None:
        self.outcome = outcome

    async def __aenter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    async def __aexit__(self, *exc) -> None:
        pass

    async def get_raw_connection(self):
        return SimpleNamespace(driver_connection=self.outcome)


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(event_bus, "_RELAY_RETRY_MIN", 0.01)
    monkeypatch.setattr(event_bus, "_RELAY_RETRY_MAX", 0.04)
    monkeypatch.setattr(event_bus, "_RELAY_TIMEOUT", 0.05)


async def _until(condition, seconds: float = 2) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.005)


async def _start(monkeypatch, engine: _Engine) -> tuple[EventBus, asyncio.Task]:
    monkeypatch.setattr(event_bus, "create_async_engine", lambda url, **kwargs: engine)
    bus = EventBus()
    return bus, asyncio.create_task(bus.run_relay(None))


async def _stop(relay: asyncio.Task) -> None:
    relay.cancel()
    # Not awaited directly: a relay that swallowed the cancellation would hang the test.
    await asyncio.wait({relay}, timeout=2)
    assert relay.cancelled(), "the relay did not stop when cancelled"


async def _client(bus: EventBus, reads: list[str] | None = None) -> _Socket:
    """A subscriber reading these projects; None: an unscoped admin."""
    socket = _Socket()
    await bus.connect(socket, None if reads is None else frozenset(UUID(p) for p in reads))
    return socket


def _entity_event(entity_id: str, *projects: str | None) -> EventMessage:
    return EventMessage.build(EventResource.DATA_ENTITY, EventAction.UPDATED, projects, id=entity_id)


async def _settle(bus: EventBus, sockets) -> None:
    """Waits until each socket got every event broadcast before that it gets: a schema event reaches all."""
    await bus.broadcast(EventMessage.build(EventResource.METADATA_KEY, EventAction.DELETED, key="settled"))
    await _until(lambda: all(s.events and s.events[-1]["data"] == {"key": "settled"} for s in sockets))


@pytest.mark.asyncio
async def test_a_subscriber_gets_the_events_of_the_projects_it_reads_and_every_schema_event() -> None:
    bus = EventBus()
    sockets = {
        "admin": await _client(bus),
        "p1": await _client(bus, [P1]),
        "p2": await _client(bus, [P2]),
        "nothing": await _client(bus, []),
    }
    events = [
        _entity_event("e1", P1),
        EventMessage.build(EventResource.LINK, EventAction.CREATED, [P1, P2], id="l1"),
        _entity_event("legacy", None),
        EventMessage.build(EventResource.METADATA_KEY, EventAction.CREATED, key="k"),
    ]
    for event in events:
        await bus.broadcast(event)
    await _settle(bus, sockets.values())

    received = {name: [e["data"].get("id", e["data"].get("key")) for e in s.events[:-1]] for name, s in sockets.items()}
    assert received == {
        "admin": ["e1", "l1", "legacy", "k"],
        "p1": ["e1", "l1", "k"],
        "p2": ["l1", "k"],
        "nothing": ["k"],
    }
    assert [e for s in sockets.values() for e in s.events if "projects" in e] == []


@pytest.mark.asyncio
async def test_the_projects_survive_the_relay_so_every_process_filters() -> None:
    sender, receiver = _relaying_bus(), EventBus()
    p1, p2 = await _client(receiver, [P1]), await _client(receiver, [P2])
    await sender.broadcast(_entity_event("e1", P1))

    for payload in _payloads(sender):
        receiver._receive(_Driver(pid=1), 2, "data_api_events", payload)
    await _settle(receiver, [p1, p2])

    assert p1.events[:-1] == [{"resource": "data_entity", "action": "updated", "data": {"id": "e1"}}]
    assert p2.events[:-1] == []


@pytest.mark.asyncio
async def test_events_are_packed_in_order_into_payloads_postgres_accepts() -> None:
    bus = _relaying_bus()
    # Multi-byte characters: the limit is in bytes.
    events = [_event(index, "é€😀" * 40) for index in range(100)]
    for event in events:
        await bus.broadcast(event)

    payloads = _payloads(bus)

    assert len(payloads) > 1 and all(len(payload.encode()) <= LIMIT for payload in payloads)
    assert [event for payload in payloads for event in json.loads(payload)] == events


@pytest.mark.parametrize(
    ("lengths", "per_payload"),
    [
        ((3998, 3998), [2]),  # [a,b] is 7999 bytes
        ((3998, 3999), [1, 1]),  # 8000 bytes
        ((2665, 2665, 2665), [3]),  # 7999 bytes
        ((2665, 2665, 2666), [2, 1]),  # 8000 bytes
    ],
)
def test_a_payload_never_exceeds_what_one_notification_takes(lengths, per_payload) -> None:
    bus = _relaying_bus()
    bus._outbox.extend(_encoded(index, length) for index, length in enumerate(lengths))

    payloads = _payloads(bus)

    assert [len(json.loads(payload)) for payload in payloads] == per_payload
    assert all(len(payload.encode()) <= LIMIT for payload in payloads)


@pytest.mark.asyncio
async def test_an_event_too_large_for_one_payload_reaches_only_local_clients(caplog) -> None:
    bus = _relaying_bus()
    socket = await _client(bus)
    largest = json.loads(_encoded(0, LIMIT - 2))
    too_large = json.loads(_encoded(1, LIMIT - 1))
    # Fewer characters than the limit, but more bytes.
    multi_byte = _event(2, "€" * 3000)

    with caplog.at_level(logging.WARNING):
        for event in (largest, too_large, multi_byte, _event(3, "")):
            await bus.broadcast(event)
        await _until(lambda: len(socket.events) == 4)

    assert [json.loads(payload) for payload in _payloads(bus)] == [[largest], [_event(3, "")]]
    warnings = [r.getMessage() for r in caplog.records if "too large to relay" in r.getMessage()]
    assert [w.split(" of ")[0] for w in warnings] == ["Event link created 1", "Event link created 2"]


@pytest.mark.asyncio
async def test_events_published_while_the_relay_is_down_are_dropped_not_sent_late(monkeypatch, fast, caplog) -> None:
    first, second = _Driver(), _Driver()
    bus, relay = await _start(monkeypatch, _Engine(first, ConnectionRefusedError(), ConnectionRefusedError(), second))
    await _until(lambda: bus._publishing)
    socket = await _client(bus)

    with caplog.at_level(logging.INFO, logger="app.services.event_bus"):
        first.lose()
        await _until(lambda: not bus._publishing)
        for index in range(3):
            await bus.broadcast(_event(index, ""))
        await _until(lambda: len(socket.events) == 3)
        # Its clients may have missed the other processes' events: closed once, so they resync.
        await _until(lambda: second.listening and socket.closed)
        await bus.broadcast(_event(9, ""))
        await _until(lambda: second.sent)
        await _stop(relay)

    assert first.sent == [] and [json.loads(p) for p in second.sent] == [[_event(9, "")]]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert sum("cannot publish" in m for m in warnings) == 1
    assert [m for m in warnings if "listening again" in m] == [
        "Event relay listening again; closed 1 clients so they resync"
    ]


@pytest.mark.asyncio
async def test_the_first_listen_is_not_a_warning(monkeypatch, fast, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="app.services.event_bus"):
        bus, relay = await _start(monkeypatch, _Engine(_Driver()))
        await _until(lambda: bus._publishing)
        await _stop(relay)

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.INFO, "Event relay listening")]


@pytest.mark.asyncio
async def test_a_notify_the_database_refuses_keeps_the_connection_and_the_clients(monkeypatch, fast, caplog) -> None:
    driver = _Driver()
    engine = _Engine(driver)
    bus, relay = await _start(monkeypatch, engine)
    await _until(lambda: bus._publishing)
    socket = await _client(bus)

    denied = asyncpg.exceptions.InsufficientPrivilegeError("permission denied for function pg_notify")
    with caplog.at_level(logging.WARNING):
        # Two refusal spells with an accepted event between them.
        for spell in (0, 10):
            driver.refuse_notify = denied
            for index in range(spell, spell + 3):
                await bus.broadcast(_event(index, ""))
                await asyncio.sleep(0.02)
            driver.refuse_notify = None
            await bus.broadcast(_event(spell + 3, ""))
            await _until(lambda: len(driver.sent) == (spell + 10) // 10)
    await _stop(relay)

    assert engine.connects == 1 and not socket.closed
    assert [json.loads(payload) for payload in driver.sent] == [[_event(3, "")], [_event(13, "")]]
    refused = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert len(refused) == 2 and all("InsufficientPrivilegeError" in message for message in refused)


@pytest.mark.asyncio
async def test_a_database_error_that_ends_the_connection_reconnects(monkeypatch, fast) -> None:
    first, second = _Driver(), _Driver()
    bus, relay = await _start(monkeypatch, _Engine(first, second))
    await _until(lambda: bus._publishing)
    socket = await _client(bus)

    first.terminated = True
    first.refuse_notify = asyncpg.exceptions.AdminShutdownError("terminating connection due to administrator command")
    await bus.broadcast(_event(0, ""))
    await _until(lambda: second.listening and socket.closed)
    await _stop(relay)

    assert second.sent == []


@pytest.mark.asyncio
async def test_a_batch_whose_notify_failed_is_not_sent_again(monkeypatch, fast) -> None:
    first, second = _Driver(), _Driver()
    first.fail_notify = True
    bus, relay = await _start(monkeypatch, _Engine(first, second))
    await _until(lambda: bus._publishing)

    await bus.broadcast(_event(0, ""))
    await _until(lambda: second.listening)
    await asyncio.sleep(0.05)
    await _stop(relay)

    assert first.terminated and second.sent == []


@pytest.mark.asyncio
async def test_events_still_queued_when_the_connection_fails_are_dropped(monkeypatch, fast) -> None:
    first, second = _Driver(), _Driver()
    first.fail_notify = True
    bus, relay = await _start(monkeypatch, _Engine(first, second))
    await _until(lambda: bus._publishing)

    # Two fill the first payload; the third waits for the next one.
    for index in range(3):
        await bus.broadcast(json.loads(_encoded(index, 3998)))
    await _until(lambda: second.listening)
    await asyncio.sleep(0.05)
    await _stop(relay)

    assert second.sent == []


@pytest.mark.asyncio
async def test_a_slow_client_is_dropped_with_one_warning(caplog) -> None:
    class _Stalled(_Socket):
        async def send_text(self, text: str) -> None:
            await asyncio.Event().wait()

    bus = EventBus()
    stalled, other = _Stalled(), _Socket()
    for socket in (stalled, other):
        await bus.connect(socket, None)
    await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING):
        # The stalled client's queue fills while the other one keeps up ...
        for index in range(520):
            await bus.broadcast(_event(index, ""))
            await asyncio.sleep(0)
        # ... then a burst finds it full many times before it is gone.
        for index in range(520, 600):
            await bus.broadcast(_event(index, ""))
        await _until(lambda: stalled.closed and len(other.events) == 600)

    assert sum("Dropping slow websocket subscriber" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.asyncio
async def test_a_closed_connection_is_noticed_at_once(monkeypatch, fast) -> None:
    first, second = _Driver(), _Driver()
    bus, relay = await _start(monkeypatch, _Engine(first, second))
    await _until(lambda: bus._publishing)

    first.lose()
    # Long before the idle ping.
    await _until(lambda: second.listening, seconds=0.5)
    await _stop(relay)


@pytest.mark.asyncio
async def test_a_silently_dead_idle_connection_is_noticed_by_the_ping(monkeypatch, fast) -> None:
    monkeypatch.setattr(event_bus, "_RELAY_PING_INTERVAL", 0.05)
    first, second = _Driver(), _Driver()
    bus, relay = await _start(monkeypatch, _Engine(first, second))
    await _until(lambda: bus._publishing)

    first.hang = True
    await _until(lambda: second.listening)
    await _stop(relay)

    assert first.terminated


@pytest.mark.asyncio
async def test_the_retry_delay_doubles_up_to_its_limit_and_resets_after_a_connection(monkeypatch, fast, caplog) -> None:
    driver = _Driver()
    refused = [ConnectionRefusedError() for _ in range(4)]
    with caplog.at_level(logging.WARNING):
        bus, relay = await _start(monkeypatch, _Engine(*refused, driver))
        await _until(lambda: bus._publishing)
        driver.lose()
        await _until(lambda: len([r for r in caplog.records if "retrying" in r.getMessage()]) == 6)
        await _stop(relay)

    delays = [r.args[-1] for r in caplog.records if "retrying" in r.getMessage()]
    assert delays == [0.01, 0.02, 0.04, 0.04, 0.01, 0.02]


@pytest.mark.asyncio
async def test_a_failure_that_is_not_the_connection_is_logged_as_an_error(monkeypatch, fast, caplog) -> None:
    driver = _Driver()
    with caplog.at_level(logging.WARNING):
        bus, relay = await _start(monkeypatch, _Engine(TypeError("unexpected keyword argument"), driver))
        await _until(lambda: bus._publishing)
        await _stop(relay)

    (failure,) = [r for r in caplog.records if "retrying" in r.getMessage()]
    assert failure.levelno == logging.ERROR and failure.exc_info[0] is TypeError


@pytest.mark.asyncio
async def test_shutdown_terminates_the_connection(monkeypatch, fast) -> None:
    driver = _Driver()
    engine = _Engine(driver)
    bus, relay = await _start(monkeypatch, engine)
    await _until(lambda: bus._publishing)

    await _stop(relay)

    assert driver.terminated and driver.sent == [] and engine.connects == 1


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_an_unresponsive_database(monkeypatch, fast) -> None:
    monkeypatch.setattr(event_bus, "_RELAY_PING_INTERVAL", 0.01)
    monkeypatch.setattr(event_bus, "_RELAY_TIMEOUT", 60)
    driver = _Driver()
    bus, relay = await _start(monkeypatch, _Engine(driver))
    await _until(lambda: bus._publishing)
    driver.hang = True
    await asyncio.sleep(0.05)

    started = time.monotonic()
    await _stop(relay)

    assert time.monotonic() - started < 0.5 and driver.terminated


@pytest.mark.asyncio
async def test_shutdown_during_an_outage_sends_nothing(monkeypatch, fast) -> None:
    first = _Driver()
    engine = _Engine(first, ConnectionRefusedError(), ConnectionRefusedError())
    bus, relay = await _start(monkeypatch, engine)
    await _until(lambda: bus._publishing)
    first.lose()
    await _until(lambda: not bus._publishing)
    await bus.broadcast(_event(0, ""))
    connects = engine.connects

    await _stop(relay)

    assert engine.connects == connects and first.sent == []


@pytest.mark.asyncio
async def test_only_notifications_data_api_sends_reach_clients(caplog) -> None:
    bus = EventBus()
    socket = await _client(bus)
    conn = _Driver(pid=1)
    garbage = ["not json", '"abc"', "5", "null", "[null]", '[1, "x"]', "[" * 3999 + "]" * 3999, '{"a": 1}']
    garbage += [json.dumps([{"resource": "<img>", "action": "created", "data": {"id": "1"}}]), '[{"evil": true}]']
    garbage += ['{"resync": true}']
    garbage += [json.dumps([{**_event(0, ""), "projects": projects}]) for projects in (None, P1, [1], [None])]

    with caplog.at_level(logging.WARNING):
        for payload in garbage:
            bus._receive(conn, 2, "data_api_events", payload)
        bus._receive(conn, 1, "data_api_events", json.dumps([_event(0, "own")]))
        bus._receive(conn, 2, "data_api_events", json.dumps([_event(1, "")]))
        await _until(lambda: socket.events)

    assert socket.events == [_event(1, "")]
    assert sum("did not send" in r.getMessage() for r in caplog.records) == len(garbage)
