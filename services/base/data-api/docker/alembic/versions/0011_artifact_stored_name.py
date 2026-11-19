"""stored file names of artifacts

Revision ID: 0011_artifact_stored_name
Revises: 0010_artifact_size_bigint
Create Date: 2026-11-18 00:00:00.000000

Adds artifacts.stored_name, the name the service generates for each uploaded file, so that an
upload never writes over a file a record points at. Existing rows keep NULL: their files stay
named after the artifact id. Adding a nullable column without a default only changes the catalog,
so it takes no time. Downgrade refuses while an artifact has a stored name: the previous version
would look for its file under the artifact id.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_artifact_stored_name"
down_revision = "0010_artifact_size_bigint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("artifacts", sa.Column("stored_name", sa.String(255), nullable=True))


def downgrade() -> None:
    named = op.get_bind().execute(sa.text("SELECT 1 FROM artifacts WHERE stored_name IS NOT NULL LIMIT 1")).first()
    if named is not None:
        raise RuntimeError(
            "Cannot downgrade: artifacts written since the upgrade are stored under generated file names that the "
            "older code cannot find. List them with SELECT m.entity_id, m.key, a.artifact_id, a.stored_name FROM "
            "artifacts a JOIN metadata_entries m ON m.id = a.metadata_entry_id WHERE a.stored_name IS NOT NULL;"
        )
    op.drop_column("artifacts", "stored_name")
