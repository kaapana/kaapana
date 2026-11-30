"""The ensure retry loop covers the lookup, not only the commit.

Skipped unless ``DATA_API_TEST_DATABASE_URL`` points at a throwaway Postgres with
the migrations applied (see ``test_ensure_atomicity_db``).
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
import tokens
from app.api.v1.endpoints import entities
from app.models.query import EnsureEntityRequest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="set DATA_API_TEST_DATABASE_URL (migrated Postgres) to run the ensure retry test",
)


class _SerializationFailure(Exception):
    sqlstate = "40001"


@pytest.mark.asyncio
async def test_serialization_failure_on_the_lookup_is_retried(monkeypatch) -> None:
    engine = create_async_engine(DB_URL.replace("postgresql://", "postgresql+asyncpg://"))
    monkeypatch.setattr(entities, "AsyncSessionLocal", async_sessionmaker(bind=engine, expire_on_commit=False))
    real_find = entities.find_one_matching
    calls = []

    async def find_failing_once(db, where, scope):
        calls.append(where)
        if len(calls) == 1:
            raise DBAPIError("SELECT ...", None, _SerializationFailure())
        return await real_find(db, where, scope)

    monkeypatch.setattr(entities, "find_one_matching", find_failing_once)
    identifier = f"test:{uuid4()}"
    request = EnsureEntityRequest.model_validate(
        {
            "where": {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier},
            "entity": {"alternative_identifiers": [identifier]},
        }
    )
    try:
        response = await entities.ensure_entity(request, access=tokens.admin_access(project=uuid4()))
    finally:
        await engine.dispose()
    assert response.created is True
    assert len(calls) == 2
