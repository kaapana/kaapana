"""Text operators on a real Postgres: literal matching and the `matches` wildcard.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
import random
import re
from uuid import uuid4

import pytest
from app.db.models import MetadataSchemaORM
from app.models.domain import DataEntity
from app.models.query import QueryRequest
from app.services.entity_query import execute_entity_query
from app.services.entity_repository import entity_to_orm
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the query tests",
)

_TEXTS = ["data_api", "dataXapi", "100%", "1000", "C:\\data", "C:data", "T2* GRE", "T2 TSE", "a/b", "ab", "x\\", ""]


def _entity(key: str, data: dict) -> DataEntity:
    return DataEntity.model_validate({"id": str(uuid4()), "metadata": [{"key": key, "data": data}]})


async def _query(entities, where_for, *, setup: str | None = None):
    """Insert ``entities(key)`` under a fresh metadata key, run each query, roll back."""
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            key = f"t-{uuid4().hex[:8]}"
            session.add(MetadataSchemaORM(key=key, schema={}))
            seeded = entities(key)
            session.add_all(entity_to_orm(e) for e in seeded)
            await session.flush()
            if setup:
                await session.execute(text(setup))
            results = []
            for where in where_for(key, seeded):
                rows, _, _ = await execute_entity_query(session, QueryRequest(where=where, limit=1000), None)
                results.append({e.id for e in rows})
            await session.rollback()
            return seeded, results
    finally:
        await engine.dispose()


def _texts(key: str) -> list[DataEntity]:
    return [_entity(key, {"text": t}) for t in _TEXTS]


def _on_text(op: str, value: str):
    return lambda key, _: [{"type": "filter", "field": f"metadata.{key}.text", "op": op, "value": value}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op, value, expected",
    [
        ("contains", "data_api", {"data_api"}),
        ("contains", "_", {"data_api"}),
        ("contains", "100%", {"100%"}),
        ("contains", "%", {"100%"}),
        ("not_contains", "_", set(_TEXTS) - {"data_api"}),
        ("starts_with", "data_", {"data_api"}),
        ("ends_with", "_api", {"data_api"}),
        ("starts_with", "%", set()),
        ("contains", "C:\\data", {"C:\\data"}),
        ("contains", "\\", {"C:\\data", "x\\"}),
        ("ends_with", "\\", {"x\\"}),
        # Already literal before; a `*` must not turn into a wildcard.
        ("contains", "T2*", {"T2* GRE"}),
        ("starts_with", "T2*", {"T2* GRE"}),
        ("contains", "a/b", {"a/b"}),
        ("matches", "T2*", {"T2* GRE", "T2 TSE"}),
        ("matches", "*T2*", {"T2* GRE", "T2 TSE"}),
        ("matches", "T2\\*", set()),
        ("matches", "T2\\* GRE", {"T2* GRE"}),
        ("matches", "*\\**", {"T2* GRE"}),
        ("matches", "data_api", {"data_api"}),
        ("matches", "data*api", {"data_api", "dataXapi"}),
        ("matches", "100%", {"100%"}),
        ("matches", "C:\\data", {"C:\\data"}),
        ("matches", "C:\\\\data", {"C:\\data"}),
        ("matches", "*\\", {"x\\"}),
        ("matches", "a/b", {"a/b"}),
        ("matches", "**a**", {"data_api", "dataXapi", "C:\\data", "C:data", "a/b", "ab"}),
        ("matches", "*", set(_TEXTS)),
        ("matches", "", {""}),
        # Case-sensitive.
        ("contains", "gre", set()),
        ("starts_with", "DATA", set()),
        ("matches", "t2*", set()),
    ],
)
async def test_text_operators_on_metadata_text(op: str, value: str, expected: set[str]) -> None:
    seeded, [hits] = await _query(_texts, _on_text(op, value))
    assert {e.metadata[0].data["text"] for e in seeded if e.id in hits} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, op, value, expected",
    [
        ("id", "contains", "_", set()),
        ("id", "starts_with", "%", set()),
        ("id", "ends_with", "%", set()),
        ("id", "not_contains", "_", {"first", "other"}),
        ("id", "matches", "*", {"first", "other"}),
        ("id", "matches", "{first}*", {"first"}),
        # A list holds the value as an element or not; matches never applies to a list.
        ("tags", "contains", "data_api", {"first"}),
        ("tags", "contains", "data_*", set()),
        ("tags", "matches", "data*", set()),
        ("tags", "matches", "*", set()),
    ],
)
async def test_text_operators_on_ids_and_lists(field: str, op: str, value: str, expected: set[str]) -> None:
    def seed(key):
        return [_entity(key, {"tags": ["data_api"]}), _entity(key, {"tags": ["dataXapi"]})]

    def where(key, seeded):
        target = f"metadata.{key}.tags" if field == "tags" else field
        leaf = {"type": "filter", "field": target, "op": op, "value": value.replace("{first}", str(seeded[0].id)[:8])}
        return [
            {
                "type": "group",
                "op": "and",
                "children": [{"type": "filter", "field": f"metadata.{key}", "op": "has_key"}, leaf],
            }
        ]

    seeded, [hits] = await _query(seed, where)
    names = dict(zip((e.id for e in seeded), ("first", "other")))
    assert {names[i] for i in hits} == expected


@pytest.mark.asyncio
async def test_text_operators_do_not_depend_on_string_quoting() -> None:
    def where(key, _):
        return [
            {"type": "filter", "field": f"metadata.{key}.text", "op": op, "value": value}
            for op, value in [("ends_with", "\\"), ("contains", "C:\\data"), ("matches", "*\\\\")]
        ]

    seeded, results = await _query(_texts, where, setup="SET standard_conforming_strings = off")
    by_id = {e.id: e.metadata[0].data["text"] for e in seeded}
    assert [{by_id[i] for i in hits} for hits in results] == [{"x\\"}, {"C:\\data"}, {"x\\"}]


_LITERAL_OPS = ("contains", "not_contains", "starts_with", "ends_with")


def _literal(op: str, value: str, s: str) -> bool:
    return {
        "contains": value in s,
        "not_contains": value not in s,
        "starts_with": s.startswith(value),
        "ends_with": s.endswith(value),
    }[op]


def _matches(pattern: str, s: str) -> bool:
    # The rule: `*` any run of characters, `\*` / `\\` a literal star / backslash, else itself.
    parts, i = [], 0
    while i < len(pattern):
        if pattern[i] == "\\" and pattern[i + 1 : i + 2] in ("*", "\\"):
            parts.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            parts.append(".*" if pattern[i] == "*" else re.escape(pattern[i]))
            i += 1
    return re.fullmatch("".join(parts), s, re.DOTALL) is not None


@pytest.mark.asyncio
async def test_text_operators_agree_with_a_python_reference() -> None:
    rng = random.Random(27)
    alphabet = "aAb%_/*\\"
    texts = ["".join(rng.choices(alphabet + "\n", k=rng.randint(0, 6))) for _ in range(60)]
    cases = [(op, "".join(rng.choices(alphabet, k=rng.randint(1, 3)))) for op in _LITERAL_OPS for _ in range(30)]
    cases += [("matches", "".join(rng.choices(alphabet, k=rng.randint(0, 5)))) for _ in range(60)]

    def where(key, _):
        return [{"type": "filter", "field": f"metadata.{key}.text", "op": op, "value": v} for op, v in cases]

    seeded, results = await _query(lambda key: [_entity(key, {"text": t}) for t in texts], where)
    failures = []
    for (op, value), hits in zip(cases, results):
        check = (lambda s: _matches(value, s)) if op == "matches" else (lambda s: _literal(op, value, s))
        if hits != {e.id for e, t in zip(seeded, texts) if check(t)}:
            failures.append((op, value))
    assert not failures


@pytest.mark.asyncio
async def test_ignore_case_keeps_the_wildcard_and_literal_rules() -> None:
    # As above with letters of both cases; for ASCII the database's lower() and Python's agree.
    rng = random.Random(41)
    alphabet = "aAbB%_/*\\"
    texts = ["".join(rng.choices(alphabet, k=rng.randint(0, 6))) for _ in range(60)]
    cases = [(op, "".join(rng.choices(alphabet, k=rng.randint(1, 3)))) for op in _LITERAL_OPS for _ in range(30)]
    cases += [("matches", "".join(rng.choices(alphabet, k=rng.randint(0, 5)))) for _ in range(60)]

    def where(key, _):
        field = f"metadata.{key}.text"
        return [{"type": "filter", "field": field, "op": op, "value": v, "ignore_case": True} for op, v in cases]

    seeded, results = await _query(lambda key: [_entity(key, {"text": t}) for t in texts], where)
    failures = []
    for (op, value), hits in zip(cases, results):
        if op == "matches":
            check = lambda s: _matches(value.lower(), s.lower())  # noqa: E731
        else:
            check = lambda s: _literal(op, value.lower(), s.lower())  # noqa: E731
        if hits != {e.id for e, t in zip(seeded, texts) if check(t)}:
            failures.append((op, value))
    assert not failures


_STORED = {
    "jane": "Doe^Jane",
    "john": "DOE^JOHN",
    "doe": "doe",
    "muller": "MÜLLER",
    "strasse": "Straße",
    "pattern": "A*B%c",
    "five": "5",
    "list": ["Doe", "SMITH"],
    "mixed": ["x", 5, True],
    "number": 5,
    "true": True,
    "null": None,
}
_STRINGS = {"jane", "john", "doe", "muller", "strasse", "pattern", "five"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op, value, expected",
    [
        ("eq", "doe^jane", {"jane"}),
        ("eq", "DOE", {"doe"}),
        # The database's lower() maps Ü under the test databases' en_US.utf8; it folds no ß into SS.
        ("eq", "müller", {"muller"}),
        ("eq", "STRASSE", set()),
        ("in", ["DOE^JANE", "Doe", 5], {"jane", "doe", "number"}),
        ("not_in", ["doe^jane", "DOE"], set(_STORED) - {"jane", "doe"}),
        # A list: one element equal but for case; a string: a substring.
        ("contains", "doe", {"jane", "john", "doe", "list"}),
        ("contains", "smith", {"list"}),
        ("not_contains", "doe", {"muller", "strasse", "pattern", "five", "mixed"}),
        ("starts_with", "doe^", {"jane", "john"}),
        ("ends_with", "JANE", {"jane"}),
        ("matches", "doe*", {"jane", "john", "doe"}),
        ("matches", "a\\*b%C", {"pattern"}),
        ("matches", "*", _STRINGS),
        ("starts_with", "%", set()),
    ],
)
async def test_ignore_case_on_metadata_values(op: str, value, expected: set[str]) -> None:
    def seed(key):
        return [_entity(key, {"v": v}) for v in _STORED.values()] + [_entity(key, {})]

    def where(key, _):
        return [{"type": "filter", "field": f"metadata.{key}.v", "op": op, "value": value, "ignore_case": True}]

    seeded, [hits] = await _query(seed, where)
    names = dict(zip((e.id for e in seeded), [*_STORED, "missing"]))
    assert {names[i] for i in hits} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op, value",
    [
        ("eq", 5),
        ("eq", True),
        ("eq", None),
        ("eq", {"a": "B"}),
        ("in", [5, True, None]),
        ("not_in", [5, None]),
        ("contains", 5),
        ("contains", True),
        ("not_contains", 5),
        ("starts_with", 5),
    ],
)
async def test_ignore_case_leaves_non_strings_as_they_compare_without_it(op: str, value) -> None:
    def seed(key):
        return [_entity(key, {"v": v}) for v in _STORED.values()] + [_entity(key, {})]

    def where(key, _):
        leaf = {"type": "filter", "field": f"metadata.{key}.v", "op": op, "value": value}
        return [leaf, {**leaf, "ignore_case": True}]

    _, [without, with_flag] = await _query(seed, where)
    assert with_flag == without
