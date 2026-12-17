"""Allow duplicate workflow titles

Revision ID: b7d4f1c92e60
Revises: a3b6e8a2a074
Create Date: 2026-12-16 17:00:00.000000

Two extensions can bring workflows with the same title. The id identifies a
workflow, the title is only for people.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d4f1c92e60"
down_revision: Union[str, None] = "a3b6e8a2a074"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index("uq_workflows_title_active", table_name="workflows")


def downgrade() -> None:
    """Downgrade schema. It fails while active workflows share a title."""
    op.create_index(
        "uq_workflows_title_active",
        "workflows",
        ["title"],
        unique=True,
        postgresql_where=sa.text("removed = false"),
    )
