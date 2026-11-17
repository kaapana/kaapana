"""ship the platform `permissions` metadata schema

Revision ID: 0009_permissions_schema
Revises: 0008_entity_link_peer_indexes
Create Date: 2026-11-17 00:00:00.000000

Registers the ``permissions`` metadata schema, which ingest has registered at run
time so far, unless the key is already registered (an existing registration is
kept). Downgrade removes the key only while its schema equals the shipped one and no
entry uses it; content cannot tell this migration's row from an identical earlier
one (e.g. ingest's), so that one is removed too.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0009_permissions_schema"
down_revision = "0008_entity_link_peer_indexes"
branch_labels = None
depends_on = None

_PERMISSIONS_KEY = "permissions"

_PERMISSIONS_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Permissions",
    "description": "Permissions and project associations for the entity",
    "properties": {
        "project": {
            "type": "string",
            "description": "Project ID that owns this entity",
        },
        "owner": {
            "type": ["string", "null"],
            "description": "Owner of the entity, null by default",
        },
    },
    "additionalProperties": True,
}


def upgrade() -> None:
    op.execute(
        sa.text(
            "INSERT INTO metadata_schemas (key, schema) "
            "VALUES (:key, CAST(:schema AS jsonb)) "
            "ON CONFLICT (key) DO NOTHING"
        ).bindparams(key=_PERMISSIONS_KEY, schema=json.dumps(_PERMISSIONS_SCHEMA))
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM metadata_schemas WHERE key = :key AND schema = CAST(:schema AS jsonb) "
            "AND NOT EXISTS (SELECT 1 FROM metadata_entries WHERE key = :key)"
        ).bindparams(key=_PERMISSIONS_KEY, schema=json.dumps(_PERMISSIONS_SCHEMA))
    )
