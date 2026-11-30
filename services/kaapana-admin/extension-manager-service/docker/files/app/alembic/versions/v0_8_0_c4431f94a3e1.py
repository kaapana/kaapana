"""v0-8-0 delete uninstalled extensions

Revision ID: c4431f94a3e1
Revises: 625fa3ea38a8
Create Date: 2026-11-23 12:00:00.000000

The uninstall job now deletes an extension as soon as its contents are uninstalled, so the
status uninstalled is no longer set. Rows that older versions left in that status are deleted.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4431f94a3e1"
down_revision: Union[str, None] = "625fa3ea38a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DELETE FROM extensions WHERE status = 'uninstalled'")


def downgrade() -> None:
    """Downgrade schema."""
    pass
