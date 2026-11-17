"""Alembic upgrades and downgrades against real Postgres.

Each test migrates a scratch database of its own, created on the server that
``DATA_API_TEST_DATABASE_URL`` points at, so that role needs CREATEDB::

    DATA_API_TEST_DATABASE_URL=postgresql://kaapanauser:kaapanapassword@localhost:5433/kaapanauser \\
        python -m pytest tests/test_migrations_db.py -q
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest

DB_URL = os.environ.get("DATA_API_TEST_DATABASE_URL")
SERVICE_DIR = Path(__file__).resolve().parents[1]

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
