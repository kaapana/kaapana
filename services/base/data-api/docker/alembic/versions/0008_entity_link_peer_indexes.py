"""entity link indexes ordered by type, then the other end

Revision ID: 0008_entity_link_peer_indexes
Revises: 0007_alternative_identifiers
Create Date: 2026-11-17 00:00:00.000000

Replaces ix_entity_links_source (source_id, link_type) and ix_entity_links_target
(target_id, link_type) by the same columns plus the other end's id, so a page of an
entity's links in (link_type, other end) order is an index range scan. The old column
lists stay index prefixes. The new indexes are built before the old ones are dropped,
so reads keep an index until the final, brief exclusive lock; writes wait for the build.
"""

from __future__ import annotations

from alembic import op

revision = "0008_entity_link_peer_indexes"
down_revision = "0007_alternative_identifiers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_entity_links_source_type_target", "entity_links", ["source_id", "link_type", "target_id"])
    op.create_index("ix_entity_links_target_type_source", "entity_links", ["target_id", "link_type", "source_id"])
    op.drop_index("ix_entity_links_source", table_name="entity_links")
    op.drop_index("ix_entity_links_target", table_name="entity_links")


def downgrade() -> None:
    op.create_index("ix_entity_links_source", "entity_links", ["source_id", "link_type"])
    op.create_index("ix_entity_links_target", "entity_links", ["target_id", "link_type"])
    op.drop_index("ix_entity_links_source_type_target", table_name="entity_links")
    op.drop_index("ix_entity_links_target_type_source", table_name="entity_links")
