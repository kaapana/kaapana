import asyncio
from uuid import uuid4

import pytest
import tokens
from app.api.v1.endpoints import entities
from app.models.domain import DataEntity
from app.models.query import EnsureEntityRequest
from fastapi import HTTPException

ADMIN = tokens.admin_access()


class _NoDatabase:
    def __getattr__(self, name):
        raise AssertionError(f"database used ({name}) before the payload was checked")

    def __call__(self):
        raise AssertionError("database session opened before the payload was checked")


def _entity_with_duplicate_key() -> DataEntity:
    return DataEntity.model_validate(
        {"id": str(uuid4()), "metadata": [{"key": "model", "data": {"a": 1}}, {"key": "model", "data": {"a": 2}}]}
    )


def test_create_rejects_duplicate_metadata_keys() -> None:
    with pytest.raises(HTTPException) as exc:
        asyncio.run(entities.create_entity(_entity_with_duplicate_key(), access=ADMIN, db=_NoDatabase()))
    assert exc.value.status_code == 400
    assert exc.value.detail == "Duplicate metadata keys: model"


def test_duplicate_keys_are_named_once_each_in_sorted_order() -> None:
    keys = ["b", "a", "unique", "b", "a", "b"]
    entity = DataEntity.model_validate({"id": str(uuid4()), "metadata": [{"key": key, "data": {}} for key in keys]})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(entities.create_entity(entity, access=ADMIN, db=_NoDatabase()))
    assert exc.value.detail == "Duplicate metadata keys: a, b"


def test_ensure_rejects_duplicate_metadata_keys(monkeypatch) -> None:
    monkeypatch.setattr(entities, "AsyncSessionLocal", _NoDatabase())
    request = EnsureEntityRequest(
        where={"type": "filter", "field": "metadata.model", "op": "has_key"},
        entity=_entity_with_duplicate_key(),
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(entities.ensure_entity(request, access=ADMIN))
    assert exc.value.status_code == 400
    assert exc.value.detail == "Duplicate metadata keys: model"
