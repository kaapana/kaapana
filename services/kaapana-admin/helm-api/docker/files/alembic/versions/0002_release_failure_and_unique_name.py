"""Keep the failure of an install on a release and make its name unique in a project.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("releases") as batch:
        batch.add_column(sa.Column("failure_reason", sa.String(), nullable=True))
        batch.create_unique_constraint("uq_releases_project_id_name", ["project_id", "name"])


def downgrade() -> None:
    with op.batch_alter_table("releases") as batch:
        batch.drop_constraint("uq_releases_project_id_name", type_="unique")
        batch.drop_column("failure_reason")
