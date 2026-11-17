"""alternative identifiers on data entities

Revision ID: 0007_alternative_identifiers
Revises: 0006_metadata_entry_unique_key
Create Date: 2026-11-17 00:00:00.000000

Adds ``data_entities.alternative_identifiers`` (text[]) with a GIN index so
entities can be found by external identifiers. Not unique by design. Downgrade
drops the column and every identifier with it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_alternative_identifiers"
down_revision = "0006_metadata_entry_unique_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "data_entities",
        sa.Column(
            "alternative_identifiers",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.create_index(
        "ix_data_entities_alternative_identifiers",
        "data_entities",
        ["alternative_identifiers"],
        postgresql_using="gin",
        postgresql_with={"fastupdate": "off"},
    )


def downgrade() -> None:
    op.drop_index("ix_data_entities_alternative_identifiers", table_name="data_entities")
    op.drop_column("data_entities", "alternative_identifiers")
