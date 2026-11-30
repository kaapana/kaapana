"""Alembic upgrades and downgrades against real Postgres.

Each test migrates a scratch database of its own, created on the server that
``DATA_API_TEST_DATABASE_URL`` points at, so that role needs CREATEDB::

    DATA_API_TEST_DATABASE_URL=postgresql://kaapanauser:kaapanapassword@localhost:5433/kaapanauser \\
        python -m pytest tests/test_migrations_db.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest
from app.system_schemas import SYSTEM_SCHEMAS

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
SERVICE_DIR = Path(__file__).resolve().parents[1]

# (key, the migration that ships it, its down_revision)
SCHEMA_MIGRATIONS = [
    ("provenance", "0003_provenance_schema", "0002_entity_links"),
    ("model", "0004_model_schema", "0003_provenance_schema"),
    ("dataset", "0005_dataset_schema", "0004_model_schema"),
    ("permissions", "0009_permissions_schema", "0008_entity_link_peer_indexes"),
]

pytestmark = pytest.mark.skipif(not DB_URL, reason="set DATA_API_TEST_DATABASE_URL to run the migration tests")


def _sql(url: str, statement: str, *args) -> list[tuple]:
    async def run() -> list[tuple]:
        conn = await asyncpg.connect(url)
        try:
            return [tuple(row) for row in await conn.fetch(statement, *args)]
        finally:
            await conn.close()

    return asyncio.run(run())


@pytest.fixture
def db():
    name = f"migrations_{uuid4().hex[:12]}"
    _sql(DB_URL, f'CREATE DATABASE "{name}"')
    try:
        yield urlsplit(DB_URL)._replace(path=f"/{name}").geturl()
    finally:
        _sql(DB_URL, f'DROP DATABASE "{name}" WITH (FORCE)')


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    # A subprocess per run: alembic's env.py reads the cached app settings at import.
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(SERVICE_DIR)}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=SERVICE_DIR, env=env, capture_output=True, text=True
    )


def _migrate(url: str, command: str, revision: str) -> None:
    result = _alembic(url, command, revision)
    assert result.returncode == 0, result.stderr


def _version(url: str) -> list[tuple]:
    return _sql(url, "SELECT version_num FROM alembic_version")


def _schemas(url: str) -> dict[str, dict]:
    return {key: json.loads(schema) for key, schema in _sql(url, "SELECT key, schema::text FROM metadata_schemas")}


def _entities(url: str, count: int) -> list[str]:
    ids = [str(uuid4()) for _ in range(count)]
    _sql(url, "INSERT INTO data_entities (id) SELECT unnest($1::uuid[])", ids)
    return ids


def _link_indexes(url: str) -> dict[str, str]:
    rows = _sql(url, "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'entity_links'")
    return {name: definition[definition.index("(") :] for name, definition in rows}


def test_link_indexes_serve_type_then_other_end_order(db) -> None:
    _migrate(db, "upgrade", "head")
    assert _link_indexes(db) == {
        "entity_links_pkey": "(id)",
        "uq_entity_links_triple": "(source_id, target_id, link_type)",
        "ix_entity_links_source_type_target": "(source_id, link_type, target_id)",
        "ix_entity_links_target_type_source": "(target_id, link_type, source_id)",
    }
    _migrate(db, "downgrade", "0007_alternative_identifiers")
    assert _link_indexes(db) == {
        "entity_links_pkey": "(id)",
        "uq_entity_links_triple": "(source_id, target_id, link_type)",
        "ix_entity_links_source": "(source_id, link_type)",
        "ix_entity_links_target": "(target_id, link_type)",
    }


def test_roundtrip_ships_and_removes_the_system_schemas(db) -> None:
    _migrate(db, "upgrade", "head")
    head = _version(db)
    assert _schemas(db) == SYSTEM_SCHEMAS
    _migrate(db, "downgrade", "0002_entity_links")
    assert _schemas(db) == {}
    _migrate(db, "downgrade", "base")
    _migrate(db, "upgrade", "head")
    assert _version(db) == head
    assert _schemas(db) == SYSTEM_SCHEMAS


@pytest.mark.parametrize("link_type, properties", [("related", "{}"), ("contains", '{"weight": 1}')])
def test_links_downgrade_refuses_links_parent_id_cannot_hold(db, link_type: str, properties: str) -> None:
    _migrate(db, "upgrade", "head")
    head = _version(db)
    source, target = _entities(db, 2)
    _sql(
        db,
        "INSERT INTO entity_links (source_id, target_id, link_type, properties) VALUES ($1, $2, $3, $4::jsonb)",
        source,
        target,
        link_type,
        properties,
    )

    result = _alembic(db, "downgrade", "0001_initial")

    assert result.returncode != 0
    assert "Cannot downgrade: some links are not 'contains' or carry properties" in result.stderr
    assert _version(db) == head
    assert _sql(db, "SELECT link_type, properties::text FROM entity_links") == [(link_type, properties)]


def test_links_downgrade_keeps_a_single_parent_in_parent_id(db) -> None:
    _migrate(db, "upgrade", "head")
    parent, child = _entities(db, 2)
    _sql(db, "INSERT INTO entity_links (source_id, target_id, link_type) VALUES ($1, $2, 'contains')", parent, child)

    _migrate(db, "downgrade", "0001_initial")
    assert _sql(db, "SELECT parent_id::text FROM data_entities WHERE id = $1", child) == [(parent,)]
    _migrate(db, "upgrade", "head")
    assert _sql(db, "SELECT source_id::text, link_type FROM entity_links WHERE target_id = $1", child) == [
        (parent, "contains")
    ]


@pytest.mark.parametrize("key, revision, previous", SCHEMA_MIGRATIONS)
def test_schema_downgrade_keeps_a_key_still_in_use(db, key: str, revision: str, previous: str) -> None:
    _migrate(db, "upgrade", "head")
    (entity,) = _entities(db, 1)
    _sql(db, "INSERT INTO metadata_entries (entity_id, key, data) VALUES ($1, $2, '{}')", entity, key)

    _migrate(db, "downgrade", previous)

    assert _schemas(db)[key] == SYSTEM_SCHEMAS[key]


@pytest.mark.parametrize("key, revision, previous", SCHEMA_MIGRATIONS)
def test_schema_migration_keeps_a_registration_it_did_not_make(db, key: str, revision: str, previous: str) -> None:
    _migrate(db, "upgrade", previous)
    _sql(db, """INSERT INTO metadata_schemas (key, schema) VALUES ($1, '{"type": "object"}')""", key)

    _migrate(db, "upgrade", revision)
    assert _schemas(db)[key] == {"type": "object"}
    _migrate(db, "downgrade", previous)
    assert _schemas(db)[key] == {"type": "object"}


def test_unique_key_migration_keeps_the_oldest_entry_per_entity_and_key(db) -> None:
    _migrate(db, "upgrade", "0005_dataset_schema")
    first, second = _entities(db, 2)
    rows = [(first, "a"), (first, "a"), (first, "b"), (second, "a"), (first, "a"), (second, "a")]
    ids = [
        _sql(db, "INSERT INTO metadata_entries (entity_id, key, data) VALUES ($1, $2, '{}') RETURNING id", *row)[0][0]
        for row in rows
    ]
    _sql(db, "INSERT INTO artifacts (metadata_entry_id, artifact_id) SELECT unnest($1::int[]), 'x'", ids)

    _migrate(db, "upgrade", "0006_metadata_entry_unique_key")
    kept = [ids[0], ids[2], ids[3]]
    assert _sql(db, "SELECT id FROM metadata_entries ORDER BY id") == [(i,) for i in kept]
    assert _sql(db, "SELECT metadata_entry_id FROM artifacts ORDER BY 1") == [(i,) for i in kept]
    unique_key = "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_metadata_entries_entity_key'"
    assert _sql(db, unique_key) == [(1,)]

    _migrate(db, "downgrade", "0005_dataset_schema")
    assert _sql(db, unique_key) == [(0,)]


def _size_type(url: str) -> list[tuple]:
    query = (
        "SELECT data_type FROM information_schema.columns WHERE table_name = 'artifacts' AND column_name = 'size_bytes'"
    )
    return _sql(url, query)


def test_artifact_sizes_widen_to_bigint_and_narrow_back_while_they_fit(db) -> None:
    _migrate(db, "upgrade", "0009_permissions_schema")
    (entity,) = _entities(db, 1)
    [(entry,)] = _sql(
        db, "INSERT INTO metadata_entries (entity_id, key, data) VALUES ($1, 'k', '{}') RETURNING id", entity
    )
    insert = "INSERT INTO artifacts (metadata_entry_id, artifact_id, size_bytes) VALUES ($1, $2, $3)"
    _sql(db, insert, entry, "small", 5)

    _migrate(db, "upgrade", "0010_artifact_size_bigint")
    assert _size_type(db) == [("bigint",)]
    _sql(db, insert, entry, "large", 2**31)
    refused = _alembic(db, "downgrade", "0009_permissions_schema")
    assert refused.returncode != 0
    assert "Cannot downgrade: some artifact sizes do not fit an integer" in refused.stderr

    _sql(db, "DELETE FROM artifacts WHERE artifact_id = 'large'")
    _migrate(db, "downgrade", "0009_permissions_schema")
    assert _size_type(db) == [("integer",)]
    assert _sql(db, "SELECT artifact_id, size_bytes FROM artifacts") == [("small", 5)]


def test_stored_names_leave_existing_artifacts_and_block_a_downgrade_while_any_is_set(db) -> None:
    _migrate(db, "upgrade", "0010_artifact_size_bigint")
    (entity,) = _entities(db, 1)
    [(entry,)] = _sql(
        db, "INSERT INTO metadata_entries (entity_id, key, data) VALUES ($1, 'k', '{}') RETURNING id", entity
    )
    _sql(db, "INSERT INTO artifacts (metadata_entry_id, artifact_id) VALUES ($1, 'before')", entry)
    table_file = "SELECT relfilenode FROM pg_class WHERE relname = 'artifacts'"
    before = _sql(db, table_file)

    _migrate(db, "upgrade", "0011_artifact_stored_name")
    # The same file: the table was not rewritten.
    assert _sql(db, table_file) == before
    assert _sql(db, "SELECT artifact_id, stored_name FROM artifacts") == [("before", None)]
    insert = "INSERT INTO artifacts (metadata_entry_id, artifact_id, stored_name) VALUES ($1, 'after', $2)"
    _sql(db, insert, entry, "0" * 32)
    refused = _alembic(db, "downgrade", "0010_artifact_size_bigint")
    assert refused.returncode != 0
    assert "Cannot downgrade: artifacts written since the upgrade are stored under generated file names" in (
        refused.stderr
    )
    assert _version(db) == [("0011_artifact_stored_name",)]
    listing = refused.stderr[refused.stderr.index("SELECT") : refused.stderr.index(";", refused.stderr.index("SELECT"))]
    assert [tuple(map(str, row)) for row in _sql(db, listing)] == [(entity, "k", "after", "0" * 32)]

    _sql(db, "DELETE FROM artifacts WHERE artifact_id = 'after'")
    _migrate(db, "downgrade", "0010_artifact_size_bigint")
    assert _sql(db, "SELECT artifact_id, size_bytes FROM artifacts") == [("before", None)]
    column = "SELECT 1 FROM information_schema.columns WHERE table_name = 'artifacts' AND column_name = 'stored_name'"
    assert _sql(db, column) == []


def _coordinates_table(url: str) -> tuple[list[tuple], ...]:
    columns = (
        "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_name = 'storage_coordinates' ORDER BY ordinal_position"
    )
    indexes = "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'storage_coordinates' ORDER BY 1"
    constraints = (
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('storage_coordinates') ORDER BY 1"
    )
    return _sql(url, columns), _sql(url, indexes), _sql(url, constraints)


def test_storage_coordinates_are_dropped_with_their_rows_and_come_back_empty(db) -> None:
    _migrate(db, "upgrade", "0011_artifact_stored_name")
    (entity,) = _entities(db, 1)
    _sql(db, "INSERT INTO storage_coordinates (entity_id, type, details) VALUES ($1, 's3', '{}')", entity)
    shape = _coordinates_table(db)

    _migrate(db, "upgrade", "0012_drop_storage_coordinates")
    assert _coordinates_table(db) == ([], [], [])
    assert _sql(db, "SELECT id::text FROM data_entities") == [(entity,)]

    _migrate(db, "downgrade", "0011_artifact_stored_name")
    assert _coordinates_table(db) == shape
    assert _sql(db, "SELECT count(*) FROM storage_coordinates") == [(0,)]


def _project_index(url: str) -> list[tuple]:
    return _sql(url, "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_metadata_entries_permissions_project'")


def _generic_plan(url: str, sql: str, args: list) -> str:
    async def run() -> str:
        conn = await asyncpg.connect(url)
        try:
            await conn.execute("SET enable_seqscan = off; SET plan_cache_mode = force_generic_plan")
            await conn.execute(f"PREPARE scoped AS {sql}")
            literals = ", ".join(f"'{arg}'" for arg in args)
            return "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN EXECUTE scoped({literals})"))
        finally:
            await conn.close()

    return asyncio.run(run())


def test_the_project_index_serves_the_scope_predicate_in_a_generic_plan(db) -> None:
    from app.auth import in_scope
    from app.db.models import DataEntityORM
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import asyncpg as asyncpg_dialect

    _migrate(db, "upgrade", "0012_drop_storage_coordinates")
    assert _project_index(db) == []
    _migrate(db, "upgrade", "0013_permissions_project_index")
    [(definition,)] = _project_index(db)
    assert definition.endswith("(((data ->> 'project'::text))) WHERE ((key)::text = 'permissions'::text)")

    # What a prepared statement runs once asyncpg's cache makes it generic: bound projects, the rest literal.
    stmt = select(DataEntityORM.id).where(in_scope(DataEntityORM.id, frozenset({uuid4(), uuid4()})))
    compiled = stmt.compile(dialect=asyncpg_dialect.dialect(), compile_kwargs={"render_postcompile": True})
    args = [compiled.params[name] for name in compiled.positiontup]
    assert "ix_metadata_entries_permissions_project" in _generic_plan(db, str(compiled), args)

    _migrate(db, "downgrade", "0012_drop_storage_coordinates")
    assert _project_index(db) == []
