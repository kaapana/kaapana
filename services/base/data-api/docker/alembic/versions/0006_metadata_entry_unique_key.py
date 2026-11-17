"""one metadata entry per entity and key

Revision ID: 0006_metadata_entry_unique_key
Revises: 0005_dataset_schema
Create Date: 2026-11-17 00:00:00.000000

Earlier create/ensure calls could store one key twice on an entity. Upgrade keeps
the oldest entry (lowest id) per (entity_id, key) and deletes the rest with their
artifact rows, so the unique constraint can be added. Downgrade only drops the
constraint; deleted entries are not restored.
"""

from __future__ import annotations

from alembic import op

revision = "0006_metadata_entry_unique_key"
down_revision = "0005_dataset_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DELETE FROM metadata_entries
        WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (PARTITION BY entity_id, key ORDER BY id) AS rank
                FROM metadata_entries
            ) AS ranked
            WHERE rank > 1
        )
        """)
    op.create_unique_constraint("uq_metadata_entries_entity_key", "metadata_entries", ["entity_id", "key"])


def downgrade() -> None:
    op.drop_constraint("uq_metadata_entries_entity_key", "metadata_entries", type_="unique")
