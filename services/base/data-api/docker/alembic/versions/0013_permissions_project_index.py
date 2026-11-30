"""index of the entities per project

Revision ID: 0013_permissions_project_index
Revises: 0012_drop_storage_coordinates
Create Date: 2026-11-28 00:00:00.000000

A partial expression index on the project of the permissions entries, serving the access scope predicate
(``permissions.project IN scope``). Writes of metadata entries wait while it is built.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_permissions_project_index"
down_revision = "0012_drop_storage_coordinates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_metadata_entries_permissions_project",
        "metadata_entries",
        [sa.text("(data ->> 'project')")],
        postgresql_where=sa.text("key = 'permissions'"),
    )


def downgrade() -> None:
    op.drop_index("ix_metadata_entries_permissions_project", table_name="metadata_entries")
