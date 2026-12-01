"""The aggregate query against a real Postgres.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with the migrations applied.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import tokens
from app.db.models import DataEntityORM, MetadataSchemaORM
from app.db.session import get_async_db
from app.main import app
from app.models.domain import DataEntity
from app.models.query import AggregateRequest, AggregateResponse
from app.services import entity_query
from app.services.entity_query import AggregateNotReturnable, execute_aggregate_query
from app.services.entity_repository import entity_to_orm
from sqlalchemy import cast, delete, event, func, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.types import Text

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="set DATA_API_TEST_DATABASE_URL to run the aggregate tests")

# The schema of the test's main key declares only "n" numeric.
SCHEMA = {"properties": {"n": {"type": "integer"}, "t": {"type": "string"}}}


def _entity(project: UUID | None = None, **entries: dict) -> DataEntity:
    metadata = [{"key": key, "data": data} for key, data in entries.items()]
    if project is not None:
        metadata.append({"key": "permissions", "data": {"project": str(project), "owner": None}})
    return DataEntity.model_validate({"id": str(uuid4()), "metadata": metadata})


async def _aggregate(seed, body, scope: frozenset[UUID] | None = None, sent: list | None = None) -> list[dict]:
    """Insert ``seed(key, other)`` under two fresh metadata keys, aggregate ``body(key, other)``, roll back.

    Returns the groups as the route renders them; ``sent`` collects the statements' parameters.
    """
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    if sent is not None:
        event.listen(engine.sync_engine, "before_cursor_execute", lambda *args: sent.append(args[3]))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            key, other = f"t-{uuid4().hex[:8]}", f"u-{uuid4().hex[:8]}"
            session.add(MetadataSchemaORM(key=key, schema=SCHEMA))
            session.add_all(entity_to_orm(e) for e in seed(key, other))
            await session.flush()
            groups = await execute_aggregate_query(session, AggregateRequest.model_validate(body(key, other)), scope)
            await session.rollback()
    finally:
        await engine.dispose()
    return AggregateResponse(groups=groups).model_dump(mode="json")["groups"]


def _by_key(groups: list[dict]) -> dict:
    return {group["key"]: group["aggregates"] for group in groups}


@pytest.mark.asyncio
async def test_each_op_per_group() -> None:
    def seed(key, _):
        return [
            _entity(**{key: {"g": "s1", "n": 3, "t": "b", "m": "CT"}}),
            _entity(**{key: {"g": "s1", "n": 10, "t": "a", "m": "CT"}}),
            _entity(**{key: {"g": "s1", "n": "x", "t": 5, "m": "MR"}}),
            _entity(**{key: {"g": "s2", "n": 1.5, "m": {"nested": "CT"}}}),
        ]

    def body(key, _):
        aggregates = {
            "count": {"op": "count"},
            "modalities": {"op": "count_distinct", "field": f"metadata.{key}.m"},
            "sum": {"op": "sum", "field": f"metadata.{key}.n"},
            "min": {"op": "min", "field": f"metadata.{key}.n"},
            "max": {"op": "max", "field": f"metadata.{key}.n"},
            "distinct": {"op": "distinct", "field": f"metadata.{key}.m"},
            "last": {"op": "max", "field": f"metadata.{key}.t"},
        }
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}

    groups = await _aggregate(seed, body)

    assert groups == [
        {
            "key": "s1",
            "aggregates": {
                "count": 3,
                "modalities": 2,
                "sum": 13,
                "min": 3,
                "max": 10,
                "distinct": ["CT", "MR"],
                "last": "b",
            },
        },
        {
            "key": "s2",
            "aggregates": {
                "count": 1,
                "modalities": 0,
                "sum": 1.5,
                "min": 1.5,
                "max": 1.5,
                "distinct": [],
                "last": None,
            },
        },
    ]


@pytest.mark.asyncio
async def test_min_and_max_compare_numbers_where_the_schema_declares_them_else_strings_only() -> None:
    def seed(key, _):
        return [
            _entity(**{key: {"g": "s", "n": 9, "u": 9, "t": "b"}}),
            _entity(**{key: {"g": "s", "n": 10, "u": True, "t": "a"}}),
            _entity(**{key: {"g": "s", "n": "x", "u": 10, "t": 5}}),
        ]

    def body(key, _):
        aggregates = {
            op + field: {"op": op, "field": f"metadata.{key}.{field}"} for op in ("min", "max") for field in "nut"
        }
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}

    assert _by_key(await _aggregate(seed, body)) == {
        "s": {"minn": 9, "maxn": 10, "minu": None, "maxu": None, "mint": "a", "maxt": "b"}
    }


@pytest.mark.asyncio
async def test_only_a_scalar_group_value_makes_a_group() -> None:
    def seed(key, other):
        values = [1.0, "a", "1", 1, True, 2.50, None, {"x": 1}, [1]]
        return [
            *(_entity(**{key: {"g": value}}) for value in values),
            _entity(**{key: {}}),
            _entity(**{other: {"g": "a"}}),
        ]

    def body(key, _):
        return {"group_by": f"metadata.{key}.g", "aggregates": {"n": {"op": "count"}}}

    groups = await _aggregate(seed, body)

    # JSON order: strings, then numbers, then booleans. 1.0 and 1 are one number, keyed as 1 whichever comes first.
    assert groups == [
        {"key": "1", "aggregates": {"n": 1}},
        {"key": "a", "aggregates": {"n": 1}},
        {"key": 1, "aggregates": {"n": 2}},
        {"key": 2.5, "aggregates": {"n": 1}},
        {"key": True, "aggregates": {"n": 1}},
    ]
    assert [type(group["key"]) for group in groups] == [str, str, int, float, bool]


@pytest.mark.asyncio
async def test_numbers_come_back_exact() -> None:
    def seed(key, _):
        values = {"big": [2**53 + 1, 2], "huge": [1e308, 1e308], "mixed": ["x", 1, True, False, 1.0, "x"]}
        return [_entity(**{key: {"g": g, "n": n, "m": n}}) for g, ns in values.items() for n in ns]

    def body(key, _):
        aggregates = {
            "sum": {"op": "sum", "field": f"metadata.{key}.n"},
            "max": {"op": "max", "field": f"metadata.{key}.n"},
            "values": {"op": "distinct", "field": f"metadata.{key}.m"},
        }
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}

    assert _by_key(await _aggregate(seed, body)) == {
        "big": {"sum": 2**53 + 3, "max": 2**53 + 1, "values": [2, 2**53 + 1]},
        "huge": {"sum": 2 * 10**308, "max": 10**308, "values": [10**308]},
        "mixed": {"sum": 2, "max": 1, "values": ["x", 1, False, True]},
    }


@pytest.mark.asyncio
async def test_a_sum_with_a_fraction_is_the_nearest_double() -> None:
    floats = [0.123456789012345, 98765.4321987654, 3.3, 2.2]

    def seed(key, _):
        return [
            *(_entity(**{key: {"g": "floats", "n": n}}) for n in floats),
            *(_entity(**{key: {"g": "past-2**53", "n": n}}) for n in (2**53 + 1, 0.5)),
        ]

    def body(key, _):
        return {"group_by": f"metadata.{key}.g", "aggregates": {"sum": {"op": "sum", "field": f"metadata.{key}.n"}}}

    assert _by_key(await _aggregate(seed, body)) == {
        "floats": {"sum": float(sum(Decimal(repr(n)) for n in floats))},
        "past-2**53": {"sum": 9007199254740994.0},
    }


@pytest.mark.asyncio
async def test_a_number_longer_than_json_may_write_is_refused() -> None:
    longest = 10**4300 - 1  # 4300 digits, as many as Python writes

    def seed(key, _):
        return [_entity(**{key: {"g": "s", "n": longest}}) for _ in range(2)]

    def body(op):
        return lambda key, _: {
            "group_by": f"metadata.{key}.g",
            "aggregates": {op: {"op": op, "field": f"metadata.{key}.n"}},
        }

    assert _by_key(await _aggregate(seed, body("max"))) == {"s": {"max": longest}}
    with pytest.raises(AggregateNotReturnable, match="Aggregate 'sum' has more digits than a JSON answer may write"):
        await _aggregate(seed, body("sum"))


@pytest.mark.asyncio
async def test_number_and_special_character_keys_find_their_distinct_values() -> None:
    # The spellings stored under one key, and the key answered.
    groups = [
        ([1, 1.0], 1),
        ([1000, 1e3], 1000),
        ([2.5], 2.5),
        ([-0.0, 0], 0),
        ([2**53 + 1], 2**53 + 1),
        ([1e308], 10**308),
        ([0.1], 0.1),
        ([True], True),
        ([False], False),
        *(([s], s) for s in ['quote"inside', "back\\slash", "new\nline", "ctl\u0001\u001f", "emoji 😀", "‮RTL"]),
        *(([s], s) for s in ["", " ", "1", "true", "null", "{}", "$1"]),
    ]

    def seed(key, _):
        return [
            _entity(**{key: {"g": spelling, "m": f"v{i}-{j}"}})
            for i, (spellings, _) in enumerate(groups)
            for j, spelling in enumerate(spellings * 2 if len(spellings) == 1 else spellings)
        ]

    def body(key, _):
        aggregates = {"n": {"op": "count"}, "d": {"op": "distinct", "field": f"metadata.{key}.m"}}
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates, "limit": 100}

    answered = {json.dumps(g["key"]): g["aggregates"] for g in await _aggregate(seed, body)}
    assert answered == {json.dumps(key): {"n": 2, "d": [f"v{i}-0", f"v{i}-1"]} for i, (_, key) in enumerate(groups)}


@pytest.mark.asyncio
async def test_each_statement_gets_only_the_time_left(monkeypatch) -> None:
    monkeypatch.setattr(entity_query, "AGGREGATE_TIMEOUT_SECONDS", 1.0)
    sleep = cast(func.pg_sleep(0.7), Text) == ""
    page = select(literal("k").label("group_key"), literal("k").label("key_text")).where(sleep)
    monkeypatch.setattr(entity_query, "_aggregate_page", lambda *_: page)
    monkeypatch.setattr(
        entity_query, "_distinct_values", lambda *_: select(literal("k"), literal(0), literal(None)).where(sleep)
    )
    distinct = {"m": {"op": "distinct", "field": "metadata.k.m"}}

    def body(*_):
        return {"group_by": "metadata.k.g", "aggregates": distinct}

    started = time.monotonic()
    # 0.7 s each would fit a timeout per statement; the second has only the 0.3 s the first left.
    with pytest.raises(AggregateNotReturnable, match="took longer than 1.0 s"):
        await _aggregate(lambda *_: [], body)
    assert 0.9 < time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_aggregates_read_another_metadata_key() -> None:
    def seed(key, other):
        return [
            _entity(**{key: {"g": "s"}, other: {"size": 5, "uid": "x"}}),
            _entity(**{key: {"g": "s"}, other: {"size": 7, "uid": "x"}}),
            _entity(**{key: {"g": "s"}}),
            _entity(**{other: {"size": 100, "uid": "y"}}),
        ]

    def body(key, other):
        aggregates = {
            "n": {"op": "count"},
            "size": {"op": "sum", "field": f"metadata.{other}.size"},
            "uids": {"op": "distinct", "field": f"metadata.{other}.uid"},
        }
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}

    assert _by_key(await _aggregate(seed, body)) == {"s": {"n": 3, "size": 12, "uids": ["x"]}}


def _sorted_seed(key, _):
    """Groups a to d: n maxima 5, 7, 5 and none."""
    return [_entity(**{key: {"g": g, "n": n}}) for g, n in (("a", 5), ("b", 7), ("c", 5), ("d", "none"), ("a", 1))]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sort, keys",
    [
        (None, ["a", "b", "c", "d"]),
        ({"by": "key", "direction": "desc"}, ["d", "c", "b", "a"]),
        ({"by": "max", "direction": "desc"}, ["b", "a", "c", "d"]),
        ({"by": "max"}, ["a", "c", "b", "d"]),
        ({"by": "n", "direction": "desc"}, ["a", "b", "c", "d"]),
    ],
    ids=["default", "key-desc", "max-desc", "max-asc", "count-desc"],
)
async def test_sort_puts_nulls_last_and_breaks_ties_by_ascending_key(sort, keys) -> None:
    def body(key, _):
        aggregates = {"max": {"op": "max", "field": f"metadata.{key}.n"}, "n": {"op": "count"}}
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates, "sort": sort}

    assert [group["key"] for group in await _aggregate(_sorted_seed, body)] == keys


# In code-point order, which a locale collation such as en_US.utf8 changes: it skips the dots, puts lower case
# first and sorts É with E.
_CODE_POINT_ORDER = ["1.2.826.1.10", "1.2.826.1.2", "1.2.826.10.1", "CT", "Zeta", "alpha", "beta", "ct", "Écho"]


@pytest.mark.asyncio
async def test_text_is_ordered_by_code_point() -> None:
    assert sorted(_CODE_POINT_ORDER) == _CODE_POINT_ORDER

    def seed(key, _):
        groups = [*reversed(_CODE_POINT_ORDER[4:]), *_CODE_POINT_ORDER[:4]]
        return [
            *(_entity(**{key: {"g": g, "t": t}}) for g in groups for t in (g.lower(), g.upper())),
            *(_entity(**{key: {"g": "all", "t": t}}) for t in reversed(_CODE_POINT_ORDER)),
        ]

    def body(**page):
        aggregates = {
            "values": {"op": "distinct", "field": "metadata.{key}.t"},
            "max": {"op": "max", "field": "metadata.{key}.t"},
            "min": {"op": "min", "field": "metadata.{key}.t"},
        }
        return lambda key, _: json.loads(
            json.dumps({"group_by": "metadata.{key}.g", "aggregates": aggregates, **page}).replace("{key}", key)
        )

    groups = await _aggregate(seed, body(limit=100))
    keys = [g["key"] for g in groups]
    pages = [await _aggregate(seed, body(limit=3, offset=offset)) for offset in range(0, 12, 3)]
    by_max = await _aggregate(seed, body(limit=100, sort={"by": "max", "direction": "desc"}))
    descending = await _aggregate(seed, body(limit=100, sort={"by": "key", "direction": "desc"}))

    assert keys == sorted([*_CODE_POINT_ORDER, "all"])
    assert [g["key"] for page in pages for g in page] == keys
    assert [g["key"] for g in descending] == keys[::-1]
    assert _by_key(groups)["all"]["values"] == _CODE_POINT_ORDER
    assert _by_key(groups)["ct"] == {"values": ["CT", "ct"], "max": "ct", "min": "CT"}
    assert [g["aggregates"]["max"] for g in by_max] == sorted((g["aggregates"]["max"] for g in groups), reverse=True)


@pytest.mark.asyncio
async def test_offset_pages_add_up_to_the_whole() -> None:
    def seed(key, _):
        return [_entity(**{key: {"g": f"s{i}", "n": i % 3}}) for i in range(8)]

    def body(page):
        sort = {"by": "max", "direction": "desc"}
        return lambda key, _: {
            "group_by": f"metadata.{key}.g",
            "aggregates": {"max": {"op": "max", "field": f"metadata.{key}.n"}},
            "sort": sort,
            **page,
        }

    whole = await _aggregate(seed, body({"limit": 100}))
    pages = [await _aggregate(seed, body({"offset": offset, "limit": 3})) for offset in (0, 3, 6)]

    assert [g["aggregates"]["max"] for g in whole] == [2, 2, 1, 1, 1, 0, 0, 0]
    assert [[g["aggregates"]["max"] for g in page] for page in pages] == [[2, 2, 1], [1, 1, 0], [0, 0]]
    assert [g["key"] for page in pages for g in page] == [g["key"] for g in whole]


@pytest.mark.asyncio
async def test_distinct_fails_rather_than_cut_a_group_short(monkeypatch) -> None:
    monkeypatch.setattr(entity_query, "MAX_DISTINCT_VALUES", 2)

    def seed(values):
        return lambda key, _: [_entity(**{key: {"g": "s", "m": m}}) for m in values]

    def body(key, _):
        return {
            "group_by": f"metadata.{key}.g",
            "aggregates": {"mods": {"op": "distinct", "field": f"metadata.{key}.m"}},
        }

    assert _by_key(await _aggregate(seed(["CT", "MR", "CT"]), body)) == {"s": {"mods": ["CT", "MR"]}}
    with pytest.raises(AggregateNotReturnable, match="Aggregate 'mods' has more than 2 distinct values"):
        await _aggregate(seed(["CT", "MR", "SEG"]), body)


@pytest.mark.asyncio
async def test_a_slow_aggregation_is_stopped_and_its_settings_end_with_the_transaction(monkeypatch) -> None:
    monkeypatch.setattr(entity_query, "AGGREGATE_TIMEOUT_SECONDS", 0.2)
    one_group = select(literal("k").label("group_key"), literal("k").label("key_text"))
    monkeypatch.setattr(entity_query, "_aggregate_page", lambda *_: one_group)
    distinct = {"m": {"op": "distinct", "field": "metadata.k.m"}}
    request = AggregateRequest.model_validate({"group_by": "metadata.k.g", "aggregates": distinct})
    # One pooled connection: the next session gets the one the aggregation used, as the next request would.
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"), pool_size=1, max_overflow=0)
    settings = select(
        func.pg_backend_pid(), func.current_setting("statement_timeout"), func.current_setting("plan_cache_mode")
    )
    try:
        async with AsyncSession(engine) as session:
            backend = (await session.execute(select(func.pg_backend_pid()))).scalar()
            monkeypatch.setattr(entity_query, "_distinct_values", lambda *_: select(func.pg_sleep(5)))
            started = time.monotonic()
            with pytest.raises(AggregateNotReturnable, match=r"took longer than 0\.2 s; narrow the query"):
                await execute_aggregate_query(session, request, None)
            assert time.monotonic() - started < 2
        async with AsyncSession(engine) as session:
            assert tuple((await session.execute(settings)).one()) == (backend, "0", "auto")
            # Committed rather than rolled back: a session-wide setting would survive this.
            fast = select(literal("k"), literal(0), func.jsonb_build_array("v"))
            monkeypatch.setattr(entity_query, "_distinct_values", lambda *_: fast)
            assert (await execute_aggregate_query(session, request, None))[0].aggregates == {"m": ["v"]}
            await session.commit()
        async with AsyncSession(engine) as session:
            assert tuple((await session.execute(settings)).one()) == (backend, "0", "auto")
            await session.execute(select(func.pg_sleep(0.5)))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_distinct_values_are_read_for_the_returned_groups_only(monkeypatch) -> None:
    monkeypatch.setattr(entity_query, "MAX_DISTINCT_VALUES", 2)

    def seed(key, _):
        small = [_entity(**{key: {"g": g, "m": "CT"}}) for g in "abc"]
        return [*small, *(_entity(**{key: {"g": "z", "m": f"uid-{i}"}}) for i in range(50))]

    def body(key, _):
        aggregates = {"n": {"op": "count"}, "mods": {"op": "distinct", "field": f"metadata.{key}.m"}}
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates, "limit": 2}

    sent = []
    groups = await _aggregate(seed, body, sent=sent)

    assert groups == [{"key": k, "aggregates": {"n": 1, "mods": ["CT"]}} for k in "ab"]
    # The values are looked up by the page's keys alone; "z", over the cap, is never read for them.
    assert ['"a"', '"b"'] in [value for params in sent for value in params]


@pytest.mark.asyncio
async def test_where_narrows_the_entities_before_grouping() -> None:
    def seed(key, _):
        return [_entity(**{key: {"g": "s", "m": m}}) for m in ("CT", "CT", "MR")]

    def body(key, _):
        where = {"type": "filter", "field": f"metadata.{key}.m", "op": "eq", "value": "CT"}
        aggregates = {"n": {"op": "count"}, "mods": {"op": "distinct", "field": f"metadata.{key}.m"}}
        return {"where": where, "group_by": f"metadata.{key}.g", "aggregates": aggregates}

    assert _by_key(await _aggregate(seed, body)) == {"s": {"n": 2, "mods": ["CT"]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", ["a", "a-and-b", "unscoped"])
async def test_groups_and_values_come_from_readable_entities_only(scoped: str) -> None:
    a, b = uuid4(), uuid4()
    scope = {"a": frozenset({a}), "a-and-b": frozenset({a, b}), "unscoped": None}[scoped]

    def seed(key, other):
        return [
            _entity(a, **{key: {"g": "shared", "n": 1, "m": "CT"}}),
            _entity(a, **{key: {"g": "shared", "n": 2, "m": "CT"}, other: {"size": 10}}),
            _entity(b, **{key: {"g": "shared", "n": 100, "m": "MR"}, other: {"size": 1000}}),
            _entity(b, **{key: {"g": "b-only", "n": 5, "m": "MR"}}),
            _entity(a, **{key: {"g": "a-only", "n": 7, "m": "US"}}),
            _entity(None, **{key: {"g": "shared", "n": 10000, "m": "XA"}}),
        ]

    def body(key, other):
        aggregates = {
            "n": {"op": "count"},
            "sum": {"op": "sum", "field": f"metadata.{key}.n"},
            "max": {"op": "max", "field": f"metadata.{key}.n"},
            "mods": {"op": "distinct", "field": f"metadata.{key}.m"},
            "size": {"op": "sum", "field": f"metadata.{other}.size"},
        }
        return {"group_by": f"metadata.{key}.g", "aggregates": aggregates}

    a_only = {"n": 1, "sum": 7, "max": 7, "mods": ["US"], "size": None}
    b_only = {"n": 1, "sum": 5, "max": 5, "mods": ["MR"], "size": None}
    expected = {
        "a": {"a-only": a_only, "shared": {"n": 2, "sum": 3, "max": 2, "mods": ["CT"], "size": 10}},
        "a-and-b": {
            "a-only": a_only,
            "b-only": b_only,
            "shared": {"n": 3, "sum": 103, "max": 100, "mods": ["CT", "MR"], "size": 1010},
        },
        "unscoped": {
            "a-only": a_only,
            "b-only": b_only,
            "shared": {"n": 4, "sum": 10103, "max": 10000, "mods": ["CT", "MR", "XA"], "size": 1010},
        },
    }[scoped]
    assert _by_key(await _aggregate(seed, body, scope)) == expected


# ---- through the route, over one pooled connection ------------------------------------------------------------


@dataclass
class Route:
    api: httpx.AsyncClient
    engine: object
    key: str
    ids: dict[str, list[UUID]]

    def body(self, **aggregates) -> dict:
        aggregates = aggregates or {"d": {"op": "distinct", "field": f"metadata.{self.key}.m"}}
        return {"group_by": f"metadata.{self.key}.g", "aggregates": aggregates}

    async def connection_state(self) -> tuple:
        """The backend, and its timeout, plan cache mode and isolation, as the next request finds them."""
        settings = ("statement_timeout", "plan_cache_mode", "transaction_isolation")
        async with AsyncSession(self.engine) as db:
            return tuple((await db.execute(select(func.pg_backend_pid(), *map(func.current_setting, settings)))).one())


@pytest_asyncio.fixture
async def route(monkeypatch):
    """Groups a (m x, y) and b (m z) under a fresh key, committed; the route on an engine of one connection."""
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"), pool_size=1, max_overflow=0)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

    async def session():
        async with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_async_db, session)
    key = f"route-{uuid4().hex[:8]}"
    entities = {g: [_entity(**{key: {"g": g, "m": m}}) for m in ms] for g, ms in (("a", "xy"), ("b", "z"))}
    async with factory() as db:
        db.add_all(entity_to_orm(e) for es in entities.values() for e in es)
        await db.commit()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/v1", headers=tokens.admin_headers()) as api:
        yield Route(api, engine, key, {g: [e.id for e in es] for g, es in entities.items()})
    async with factory() as db:
        await db.execute(
            delete(DataEntityORM).where(DataEntityORM.id.in_([e.id for es in entities.values() for e in es]))
        )
        await db.commit()
    await engine.dispose()


def _slow(*_):
    return select(func.pg_sleep(5))


def _boom(*_):
    raise RuntimeError("between the statements")


OUTCOMES = {
    "success": ({}, None, 200, None),
    "budget": ({}, 1000, 422, "lower the limit"),
    "over-cap": ({"MAX_DISTINCT_VALUES": 1}, None, 422, "more than 1 distinct values"),
    "page-cancelled": ({"AGGREGATE_TIMEOUT_SECONDS": 0.2, "_aggregate_page": _slow}, None, 422, "took longer"),
    "values-cancelled": ({"AGGREGATE_TIMEOUT_SECONDS": 0.2, "_distinct_values": _slow}, None, 422, "took longer"),
    "error-between": ({"_distinct_values": _boom}, None, 500, None),
}


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_the_request_leaves_its_connection_as_it_found_it(route, monkeypatch, outcome) -> None:
    patches, limit, status, detail = OUTCOMES[outcome]
    for name, value in patches.items():
        monkeypatch.setattr(entity_query, name, value)
    before = await route.connection_state()
    body = route.body()
    if limit:
        second = {"op": "distinct", "field": f"metadata.{route.key}.m"}
        body = {**route.body(d=second, e=second), "limit": limit}

    response = await route.api.post("/entities/query/aggregate", json=body)

    assert response.status_code == status
    if detail:
        assert detail in response.json()["detail"]
    assert before == (before[0], "0", "auto", "read committed")
    assert await route.connection_state() == before


async def test_the_request_runs_in_one_snapshot_with_its_own_settings(route, monkeypatch) -> None:
    real = entity_query._execute
    seen = []
    other = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))

    async def between(session, deadline, stmt):
        seen.append((await session.execute(text("SHOW transaction_isolation"))).scalar())
        if len(seen) == 2:
            # Committed between the page and its values: a's value changes, b goes.
            async with other.begin() as connection:
                a = 'UPDATE metadata_entries SET data = data || \'{"m": "changed"}\' WHERE entity_id = ANY(:ids)'
                await connection.execute(text(a), {"ids": route.ids["a"]})
                await connection.execute(delete(DataEntityORM).where(DataEntityORM.id.in_(route.ids["b"])))
        return await real(session, deadline, stmt)

    monkeypatch.setattr(entity_query, "_execute", between)
    try:
        distinct = {"op": "distinct", "field": f"metadata.{route.key}.m"}
        response = await route.api.post("/entities/query/aggregate", json=route.body(n={"op": "count"}, d=distinct))
    finally:
        await other.dispose()

    assert seen == ["repeatable read", "repeatable read"]
    assert response.json() == {
        "groups": [
            {"key": "a", "aggregates": {"d": ["x", "y"], "n": 2}},
            {"key": "b", "aggregates": {"d": ["z"], "n": 1}},
        ]
    }


async def test_each_statement_runs_with_the_time_left_and_a_custom_plan(route, monkeypatch) -> None:
    settings = ("statement_timeout", "plan_cache_mode")
    state = func.jsonb_build_array(*map(func.current_setting, settings))
    monkeypatch.setattr(entity_query, "_distinct_values", lambda *_: select(literal('"a"'), literal(0), state))

    response = await route.api.post("/entities/query/aggregate", json=route.body())

    [a, _] = response.json()["groups"]
    timeout, plan_cache_mode = a["aggregates"]["d"]
    assert 20000 < int(timeout.removesuffix("ms")) <= entity_query.AGGREGATE_TIMEOUT_SECONDS * 1000
    assert plan_cache_mode == "force_custom_plan"
