"""v0-8-0 delete uninstalled extensions

Revision ID: c4431f94a3e1
Revises: 625fa3ea38a8
Create Date: 2026-11-23 12:00:00.000000

The uninstall job now deletes an extension as soon as its contents are uninstalled, so the
status uninstalled is no longer set. Rows that older versions left in that status are deleted
and the value is removed from extension_status. content_status keeps it.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4431f94a3e1"
down_revision: Union[str, None] = "625fa3ea38a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EXTENSION_STATUS_VALUES = (
    "pending",
    "pulling",
    "pulling_failed",
    "installing",
    "installing_failed",
    "installed",
    "uninstalling",
    "uninstalling_failed",
    "updating",
    "update_failed",
)


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DELETE FROM extensions WHERE status = 'uninstalled'")
    op.execute("ALTER TYPE extension_status RENAME TO extension_status_old")
    values = ", ".join(f"'{value}'" for value in EXTENSION_STATUS_VALUES)
    op.execute(f"CREATE TYPE extension_status AS ENUM ({values})")
    op.execute("ALTER TABLE extensions ALTER COLUMN status DROP DEFAULT")
    op.execute("ALTER TABLE extensions ALTER COLUMN status TYPE extension_status USING status::text::extension_status")
    op.execute("ALTER TABLE extensions ALTER COLUMN status SET DEFAULT 'pending'")
    op.execute("DROP TYPE extension_status_old")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TYPE extension_status ADD VALUE IF NOT EXISTS 'uninstalled' AFTER 'uninstalling'")
