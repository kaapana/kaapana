"""artifact sizes as 64-bit integers

Revision ID: 0010_artifact_size_bigint
Revises: 0009_permissions_schema
Create Date: 2026-11-18 00:00:00.000000

Widens artifacts.size_bytes from integer to bigint, so an upload of 2 GiB or more can record
its size. Changing the column type rewrites the artifacts table (one row per artifact) under an
exclusive lock, so artifact reads and writes wait until it is done (about one second per million
artifact rows). Downgrade refuses while a size does not fit an integer.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_artifact_size_bigint"
down_revision = "0009_permissions_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "artifacts", "size_bytes", type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=True
    )


def downgrade() -> None:
    too_large = op.get_bind().execute(sa.text("SELECT 1 FROM artifacts WHERE size_bytes > 2147483647 LIMIT 1")).first()
    if too_large is not None:
        raise RuntimeError(
            "Cannot downgrade: some artifact sizes do not fit an integer. Remove those artifacts before "
            "downgrading; list them with SELECT * FROM artifacts WHERE size_bytes > 2147483647;"
        )
    op.alter_column(
        "artifacts", "size_bytes", type_=sa.Integer(), existing_type=sa.BigInteger(), existing_nullable=True
    )
