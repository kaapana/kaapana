"""Allow one release per project for a chart that is not multi_deployable.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_releases_project_id_chart_id"


def upgrade() -> None:
    # The column needs no default, because the table has no rows when this migration runs.
    with op.batch_alter_table("releases") as batch:
        batch.add_column(sa.Column("multi_deployable", sa.Boolean(), nullable=False))
    op.create_index(
        INDEX_NAME,
        "releases",
        ["project_id", "chart_id"],
        unique=True,
        postgresql_where=sa.text("NOT multi_deployable"),
        sqlite_where=sa.text("NOT multi_deployable"),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="releases")
    with op.batch_alter_table("releases") as batch:
        batch.drop_column("multi_deployable")
