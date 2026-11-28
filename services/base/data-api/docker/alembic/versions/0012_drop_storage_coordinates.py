"""drop storage coordinates

Revision ID: 0012_drop_storage_coordinates
Revises: 0011_artifact_stored_name
Create Date: 2026-11-28 00:00:00.000000

Drops the storage_coordinates table: storage-api keeps where an entity's bytes lie. Its rows are
discarded, not moved; they were experimental data. The drop also takes an exclusive lock on
data_entities, whose foreign key triggers it removes, so entity reads and writes wait until it
commits; it rewrites nothing, so that is brief.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_drop_storage_coordinates"
down_revision = "0011_artifact_stored_name"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index(op.f("ix_storage_coordinates_entity_id"), table_name="storage_coordinates")
    op.drop_table("storage_coordinates")


def downgrade() -> None:
    # The table comes back empty: the upgrade discarded its rows.
    op.create_table(
        "storage_coordinates",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_entities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_index(
        op.f("ix_storage_coordinates_entity_id"),
        "storage_coordinates",
        ["entity_id"],
        unique=False,
    )
