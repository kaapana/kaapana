"""Query paths that only fail on a real Postgres (runtime errors, not compile errors).

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from app.db.models import EntityLinkORM, MetadataSchemaORM
from app.models.domain import DataEntity
from app.models.query import QueryRequest
from app.services.entity_query import execute_entity_query
from app.services.entity_repository import entity_to_orm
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
            results = await execute_entity_query(session, request_for(key, entities))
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
            rows, total, _ = await execute_entity_query(session, QueryRequest(where=where))
            await session.rollback()
    finally:
        await engine.dispose()
    assert total == 1
    assert [e.id for e in rows] == [leaf.id]
