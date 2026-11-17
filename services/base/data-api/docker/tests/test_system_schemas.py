"""The platform-shipped system schemas must be valid and self-consistent."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from app.system_schemas import (
    DATASET_SCHEMA,
    DATASET_SCHEMA_KEY,
    MODEL_SCHEMA,
    MODEL_SCHEMA_KEY,
    PERMISSIONS_SCHEMA,
    PROVENANCE_SCHEMA,
    PROVENANCE_SCHEMA_KEY,
    SYSTEM_SCHEMAS,
)
from jsonschema import Draft7Validator

_VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

# The migration that last shipped each key, its constants' prefix and the sha256 of the
# shipped schema. A shipped migration is frozen (installs that ran it keep its content):
# a schema change needs a NEW migration, its entry here and its hash.
_SHIPPED_BY = {
    "provenance": (
        "0003_provenance_schema",
        "_PROVENANCE",
        "82c185d942a7e1438ad8347a2fc282fcdc35839a391e06439704c581e7b47cfc",
    ),
    "model": ("0004_model_schema", "_MODEL", "fc67093f0769b65d3d452275496d353f2a82e191a414bdef6db8ce7de3ff481b"),
    "dataset": ("0005_dataset_schema", "_DATASET", "f88f769e4c31c674a65aa1ea1827e6bcc33de03b8c53bc0fcc190c38386bba78"),
    "permissions": (
        "0009_permissions_schema",
        "_PERMISSIONS",
        "82ccd25a336a0f86f38421678ac4e68afb913c569cbfdf3e175d4063498a8006",
    ),
}


def test_provenance_schema_is_valid_draft7() -> None:
    # The data-api validates registrations with Draft7Validator.check_schema;
    # a malformed system schema would break the migration that ships it.
    Draft7Validator.check_schema(PROVENANCE_SCHEMA)


def test_provenance_schema_is_json_serialisable() -> None:
    # The alembic migration ships it as a JSONB document.
    assert json.loads(json.dumps(PROVENANCE_SCHEMA)) == PROVENANCE_SCHEMA


def test_provenance_records_execution_context_fields() -> None:
    props = PROVENANCE_SCHEMA["properties"]
    for field in (
        "workflow_name",
        "workflow_run_id",
        "task_id",
        "image",
        "produced_at",
        "project",
        "upstream_entity_ids",
    ):
        assert field in props, f"provenance schema missing '{field}'"
    # Permissive so producers can add context without a schema bump.
    assert PROVENANCE_SCHEMA["additionalProperties"] is True


def test_system_schemas_registry_includes_provenance() -> None:
    assert SYSTEM_SCHEMAS[PROVENANCE_SCHEMA_KEY] is PROVENANCE_SCHEMA


def test_provenance_accepts_a_typical_payload() -> None:
    payload = {
        "workflow_name": "data-api-finetune-demo_v1",
        "workflow_run_id": "manual__2026-05-31T00:00:00+00:00",
        "task_id": "upload_model",
        "image": "registry/data-api-upload:0.0.0",
        "produced_at": "2026-05-31T00:00:00+00:00",
        "project": "admin",
        "upstream_entity_ids": ["a", "b"],
    }
    Draft7Validator(PROVENANCE_SCHEMA).validate(payload)


def test_model_schema_is_valid_draft7() -> None:
    Draft7Validator.check_schema(MODEL_SCHEMA)


def test_model_schema_is_json_serialisable() -> None:
    # The alembic migration ships it as a JSONB document.
    assert json.loads(json.dumps(MODEL_SCHEMA)) == MODEL_SCHEMA


def test_system_schemas_registry_includes_model() -> None:
    assert SYSTEM_SCHEMAS[MODEL_SCHEMA_KEY] is MODEL_SCHEMA


def test_model_is_permissive() -> None:
    # The demo only needs the key to exist; real models carry arbitrary fields.
    assert MODEL_SCHEMA["additionalProperties"] is True


def test_model_accepts_a_typical_payload() -> None:
    payload = {
        "name": "dummy-finetuned-model",
        "framework": "dummy",
        "trained_from_scratch": True,
        "base_model_entity_ids": ["a", "b"],
    }
    Draft7Validator(MODEL_SCHEMA).validate(payload)


def test_dataset_schema_is_valid_draft7() -> None:
    Draft7Validator.check_schema(DATASET_SCHEMA)


def test_dataset_schema_is_json_serialisable() -> None:
    # The alembic migration ships it as a JSONB document.
    assert json.loads(json.dumps(DATASET_SCHEMA)) == DATASET_SCHEMA


def test_system_schemas_registry_includes_dataset() -> None:
    assert SYSTEM_SCHEMAS[DATASET_SCHEMA_KEY] is DATASET_SCHEMA


def test_dataset_is_permissive_with_required_name() -> None:
    # Producers (ingestion DAG, UI) only need the key to exist;
    # extra fields are allowed, but a dataset must at least carry a name.
    assert DATASET_SCHEMA["additionalProperties"] is True
    assert DATASET_SCHEMA["required"] == ["name"]


def test_dataset_accepts_a_typical_payload() -> None:
    Draft7Validator(DATASET_SCHEMA).validate({"name": "cohort-a"})


def test_dataset_rejects_payload_without_name() -> None:
    from jsonschema import ValidationError

    with pytest.raises(ValidationError):
        Draft7Validator(DATASET_SCHEMA).validate({"description": "no name"})


def test_permissions_accepts_what_ingest_stamps() -> None:
    Draft7Validator.check_schema(PERMISSIONS_SCHEMA)
    Draft7Validator(PERMISSIONS_SCHEMA).validate({"project": "8a3e0c1e-0000-4000-8000-000000000000", "owner": None})


def test_every_system_schema_is_shipped_by_a_migration() -> None:
    assert set(SYSTEM_SCHEMAS) == set(_SHIPPED_BY)


@pytest.mark.parametrize("key", sorted(_SHIPPED_BY))
def test_migration_ships_the_module_schema(key: str) -> None:
    revision, prefix, digest = _SHIPPED_BY[key]
    spec = importlib.util.spec_from_file_location(revision, _VERSIONS / f"{revision}.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    shipped = getattr(migration, f"{prefix}_SCHEMA")
    assert getattr(migration, f"{prefix}_KEY") == key
    assert shipped == SYSTEM_SCHEMAS[key]
    assert hashlib.sha256(json.dumps(shipped, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == digest
