"""ship the platform `dataset` metadata schema

Revision ID: 0005_dataset_schema
Revises: 0004_model_schema
Create Date: 2026-06-02 00:00:00.000000

Registers the platform-shipped ``dataset`` metadata schema unless the key is
already registered (an existing registration is kept). Downgrade removes the key only
while its schema equals the shipped one and no entry uses it; content cannot tell this
migration's row from an identical earlier one, so that one is removed too.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0005_dataset_schema"
down_revision = "0004_model_schema"
branch_labels = None
depends_on = None

_DATASET_KEY = "dataset"

_DATASET_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Dataset",
    "description": "Marks an entity as a dataset; members are attached via 'contains' links.",
    "properties": {
        "name": {
            "type": "string",
            "title": "Dataset name",
            "description": "Human-readable name of the dataset.",
        },
    },
    "required": ["name"],
    "additionalProperties": True,
}


def upgrade() -> None:
    op.execute(
        sa.text(
            "INSERT INTO metadata_schemas (key, schema) "
            "VALUES (:key, CAST(:schema AS jsonb)) "
            "ON CONFLICT (key) DO NOTHING"
        ).bindparams(key=_DATASET_KEY, schema=json.dumps(_DATASET_SCHEMA))
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM metadata_schemas WHERE key = :key AND schema = CAST(:schema AS jsonb) "
            "AND NOT EXISTS (SELECT 1 FROM metadata_entries WHERE key = :key)"
        ).bindparams(key=_DATASET_KEY, schema=json.dumps(_DATASET_SCHEMA))
    )
