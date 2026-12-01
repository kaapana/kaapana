"""Query paths that only fail on a real Postgres (runtime errors, not compile errors).

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from app.db.models import EntityLinkORM, MetadataSchemaORM
from app.models.domain import DataEntity
from app.models.query import QueryRequest
from app.services.entity_query import (
    _equal_ignoring_case,
    _json_literal,
    _metadata_in_expr,
    _metadata_not_in_expr,
    execute_entity_query,
    find_one_matching,
)
from app.services.entity_repository import entity_to_orm
from sqlalchemy import Integer, Text, cast, column, event, false, or_, select, true, values
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the query tests",
)


def _entity(*metadata: tuple[str, dict]) -> DataEntity:
    return DataEntity.model_validate(
        {"id": str(uuid4()), "metadata": [{"key": key, "data": data} for key, data in metadata]}
    )


async def _run(seed, request_for):
    """Insert ``seed(key)`` under a fresh metadata key, run the query, roll back."""
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            key = f"t-{uuid4().hex[:8]}"
            session.add(MetadataSchemaORM(key=key, schema={"properties": {"score": {"type": "number"}}}))
            entities = seed(key)
            session.add_all(entity_to_orm(e) for e in entities)
            await session.flush()
            results = await execute_entity_query(session, request_for(key, entities), None)
            await session.rollback()
            return entities, results
    finally:
        await engine.dispose()


def _has_key(key: str) -> dict:
    return {"type": "filter", "field": f"metadata.{key}", "op": "has_key"}


@pytest.mark.asyncio
async def test_numeric_sort_puts_non_numbers_last() -> None:
    def seed(key):
        return [_entity((key, {"score": "high"})), _entity((key, {"score": 10})), _entity((key, {"score": 9}))]

    def request(key, _):
        return QueryRequest(where=_has_key(key), sort={"field": f"metadata.{key}.score"})

    (text, ten, nine), (rows, _, _) = await _run(seed, request)
    assert [e.id for e in rows] == [nine.id, ten.id, text.id]


@pytest.mark.asyncio
async def test_boolean_comparison_runs() -> None:
    def seed(key):
        return [_entity((key, {"flag": True})), _entity((key, {"flag": False}))]

    def request(key, _):
        return QueryRequest(where={"type": "filter", "field": f"metadata.{key}.flag", "op": "gt", "value": False})

    (yes, _no), (rows, _, _) = await _run(seed, request)
    assert [e.id for e in rows] == [yes.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [2**53 + 1, 10**400], ids=["past-float-precision", "past-float-range"])
async def test_integer_comparison_is_exact(bound: int) -> None:
    def seed(key):
        return [_entity((key, {"score": bound})), _entity((key, {"score": bound + 1}))]

    def request(key, _):
        return QueryRequest(where={"type": "filter", "field": f"metadata.{key}.score", "op": "gt", "value": bound})

    (_equal, above), (rows, _, _) = await _run(seed, request)
    assert [e.id for e in rows] == [above.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op, value, matches",
    [
        ("gte", 0.1, True),
        ("lt", 0.1, False),
        ("lte", 2.675, True),
        ("gt", 2.675, False),
        ("gte", 1e-7, True),
        ("eq", 0.1, True),
        ("in", [0.1, 2.675], True),
        ("not_in", [0.1], False),
    ],
)
async def test_a_float_compares_as_written(op: str, value, matches: bool) -> None:
    def seed(key):
        return [_entity((key, {"score": value[0] if isinstance(value, list) else value}))]

    def request(key, _):
        return QueryRequest(where={"type": "filter", "field": f"metadata.{key}.score", "op": op, "value": value})

    (stored,), (rows, _, _) = await _run(seed, request)
    assert [e.id for e in rows] == ([stored.id] if matches else [])


def _descendant_of(entity: DataEntity) -> dict:
    return {
        "type": "filter",
        "field": "links",
        "op": "descendant_of",
        "value": {"entity_id": str(entity.id), "link_type": "contains"},
    }


@pytest.mark.asyncio
async def test_two_traversal_filters_in_one_query() -> None:
    root, mid, leaf = _entity(), _entity(), _entity()
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            session.add_all(entity_to_orm(e) for e in (root, mid, leaf))
            await session.flush()
            session.add_all(
                [
                    EntityLinkORM(source_id=root.id, target_id=mid.id, link_type="contains"),
                    EntityLinkORM(source_id=mid.id, target_id=leaf.id, link_type="contains"),
                ]
            )
            await session.flush()
            where = {"type": "group", "op": "and", "children": [_descendant_of(root), _descendant_of(mid)]}
            rows, total, _ = await execute_entity_query(session, QueryRequest(where=where), None)
            await session.rollback()
    finally:
        await engine.dispose()
    assert total == 1
    assert [e.id for e in rows] == [leaf.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["identifier", "identifier-and-project"])
async def test_ensure_lookup_returns_the_oldest_match(scoped: bool) -> None:
    identifier, project = f"test:{uuid4()}", str(uuid4())

    def carrier(id_prefix: int, created_at: str | None) -> DataEntity:
        entity_id = UUID(int=(uuid4().int & ~(0xFF << 120)) | (id_prefix << 120))
        permissions = {"key": "permissions", "data": {"project": project, "owner": None}}
        return DataEntity.model_validate(
            {
                "id": entity_id,
                "created_at": created_at,
                "alternative_identifiers": [identifier],
                "metadata": [permissions],
            }
        )

    # The newer one sorts first by id and is stored first, so neither order can stand in for age.
    newer, older = carrier(0x00, None), carrier(0xFF, "2000-01-01T00:00:00Z")
    by_identifier = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier}
    by_project = {"type": "filter", "field": "metadata.permissions.project", "op": "eq", "value": project}
    where = {"type": "group", "op": "and", "children": [by_identifier, by_project]} if scoped else by_identifier
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            for entity in (newer, older):
                session.add(entity_to_orm(entity))
                await session.flush()
            match = await find_one_matching(session, QueryRequest(where=where).where, None)
            await session.rollback()
    finally:
        await engine.dispose()
    assert match.id == older.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where",
    [
        {"type": "filter", "field": "metadata.permissions.project", "op": "eq", "value": "no-such-project"},
        {"type": "filter", "field": "metadata.dataset", "op": "has_key"},
    ],
    ids=["project", "has-key"],
)
async def test_ensure_lookup_finds_the_matches_before_ordering_them(where: dict) -> None:
    # Folded into the ordered query, the filter may run along the created_at index over every row:
    # slow on a miss, and under SERIALIZABLE it read-locks far more than the lookup needs.
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    sent: list[tuple] = []
    event.listen(
        engine.sync_engine, "before_cursor_execute", lambda _c, _cur, sql, params, *_: sent.append((sql, params))
    )
    try:
        async with async_sessionmaker(bind=engine)() as session:
            await find_one_matching(session, QueryRequest(where=where).where, None)
            [(lookup, params)] = [(sql, params) for sql, params in sent if sql.lstrip().startswith("WITH")]
            connection = await session.connection()
            plan = "\n".join((await connection.exec_driver_sql("EXPLAIN " + lookup, params)).scalars())
    finally:
        await engine.dispose()
    assert "CTE Scan on matches" in plan
    assert "ix_data_entities_created_at" not in plan


# ---- in / not_in on metadata: one array comparison, the meaning of one equality per member ---------------------

_DOCS = [
    {"p": "a"},
    {"p": "A"},
    {"p": 1},
    {"p": 1.0},
    {"p": "1"},
    {"p": True},
    {"p": False},
    {"p": None},
    {"p": [1, "a"]},
    {"p": {"a": 1}},
    {"p": 2.5},
    {"p": ""},
    {},
]
_OPERANDS = [
    [],
    ["a"],
    ["A"],
    [1],
    [1.0],
    ["1"],
    [True],
    [False, 0],
    [None],
    [None, None],
    ["a", None],
    [1, "a", True, None],
    [[1, "a"]],
    [{"a": 1}],
    [2.5],
    [""],
    [*(f"s{i}" for i in range(20)), "a", 1],
]


def _one_equality_per_member(json_expr, op: str, items: list, ignore_case: bool):
    """in / not_in as compiled before the array form."""
    if not items:
        return false() if op == "in" else true()
    clauses = [
        json_expr.is_(None)
        if item is None
        else _equal_ignoring_case(json_expr, item)
        if ignore_case and isinstance(item, str)
        else json_expr == _json_literal(item)
        for item in items
    ]
    return or_(*clauses) if op == "in" else ~or_(*clauses)


_CASES = [(op, items, ignore_case) for op in ("in", "not_in") for ignore_case in (False, True) for items in _OPERANDS]


async def _truth_table(expression, cases=_CASES) -> list[list]:
    """Per case, ``expression(json_expr, op, items, ignore_case)`` on every stored value, as text."""
    docs = values(column("i", Integer), column("doc", JSONB), name="docs").data(list(enumerate(_DOCS)))
    value = docs.c.doc["p"]
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    rows = []
    try:
        async with engine.connect() as connection:
            for op, items, ignore_case in cases:
                truth = cast(expression(value, op, items, ignore_case), Text)
                stmt = select(truth).select_from(docs).order_by(docs.c.i)
                rows.append((await connection.execute(stmt)).scalars().all())
    finally:
        await engine.dispose()
    return rows


def _array_form(json_expr, op: str, items: list, ignore_case: bool):
    build = _metadata_in_expr if op == "in" else _metadata_not_in_expr
    return build(json_expr, items, ignore_case)


@pytest.mark.asyncio
async def test_in_and_not_in_mean_what_one_equality_per_member_meant() -> None:
    # Compared as SQL's three values: a NULL (missing path) negated by not_in stays NULL, so it matches nothing.
    assert await _truth_table(_array_form) == await _truth_table(_one_equality_per_member)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op, items, ignore_case, doc, truth",
    [
        ("in", [1.0], False, {"p": 1}, "true"),
        ("in", ["1"], False, {"p": 1}, "false"),
        ("in", [None], False, {}, "true"),
        ("in", [None], False, {"p": None}, "false"),
        ("in", ["a"], False, {"p": [1, "a"]}, "false"),
        ("in", [[1, "a"]], False, {"p": [1, "a"]}, "true"),
        ("in", ["A"], True, {"p": "a"}, "true"),
        ("in", ["A"], True, {"p": 1}, "false"),
        ("not_in", ["a"], False, {}, None),
        ("not_in", ["a"], False, {"p": None}, "true"),
        ("not_in", ["a", None], False, {}, "false"),
        ("not_in", [], False, {}, "true"),
    ],
)
async def test_in_and_not_in_truth(op: str, items: list, ignore_case: bool, doc: dict, truth) -> None:
    [row] = await _truth_table(_array_form, [(op, items, ignore_case)])
    assert row[_DOCS.index(doc)] == truth


@pytest.mark.asyncio
async def test_not_in_matches_no_entity_without_the_key_or_the_path() -> None:
    def seed(key):
        return [_entity((key, {"p": "x"})), _entity((key, {})), _entity((f"{key}-other", {"p": "x"}))]

    def request(key, _):
        return QueryRequest(where={"type": "filter", "field": f"metadata.{key}.p", "op": "not_in", "value": ["y"]})

    (with_path, _without_path, _without_key), (rows, _, _) = await _run(seed, request)
    assert [e.id for e in rows] == [with_path.id]
