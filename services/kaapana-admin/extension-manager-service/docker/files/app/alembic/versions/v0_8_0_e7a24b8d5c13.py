"""v0-8-0 describe extensions

Revision ID: e7a24b8d5c13
Revises: c4431f94a3e1
Create Date: 2026-12-16 12:00:00.000000

Manifests now require displayName, description and maturity, and the content type workflow-v1
is called workflow. Stored manifests and pending updates get the missing fields (displayName
from name, a placeholder description, maturity experimental), and workflow-v1 becomes workflow
in the manifests and in contents. The downgrade renames the content type back and keeps the
added fields, which the previous manifest model ignores.
"""

from typing import Any, Callable, Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a24b8d5c13"
down_revision: Union[str, None] = "c4431f94a3e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PLACEHOLDER_DESCRIPTION = "No description available."

extensions = sa.table(
    "extensions", sa.column("id", sa.Uuid), sa.column("manifest", sa.JSON), sa.column("pending_update", sa.JSON)
)
contents = sa.table("contents", sa.column("content_type", sa.String))


def _rename_content_types(manifest: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    return {
        **manifest,
        "contents": [
            {**content, "contentType": new if content.get("contentType") == old else content.get("contentType")}
            for content in manifest.get("contents", [])
        ],
    }


def _describe(manifest: dict[str, Any]) -> dict[str, Any]:
    described = {
        "displayName": manifest["name"],
        "description": PLACEHOLDER_DESCRIPTION,
        "maturity": "experimental",
        **manifest,
    }
    return _rename_content_types(described, "workflow-v1", "workflow")


def _migrate_extensions(convert: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    connection = op.get_bind()
    for row in connection.execute(sa.select(extensions.c.id, extensions.c.manifest, extensions.c.pending_update)).all():
        values: dict[str, Any] = {"manifest": convert(row.manifest)}
        if row.pending_update is not None:
            values["pending_update"] = {**row.pending_update, "manifest": convert(row.pending_update["manifest"])}
        connection.execute(sa.update(extensions).where(extensions.c.id == row.id).values(**values))


def upgrade() -> None:
    """Upgrade schema."""
    _migrate_extensions(_describe)
    op.execute(contents.update().where(contents.c.content_type == "workflow-v1").values(content_type="workflow"))


def downgrade() -> None:
    """Downgrade schema."""
    _migrate_extensions(lambda manifest: _rename_content_types(manifest, "workflow", "workflow-v1"))
    op.execute(contents.update().where(contents.c.content_type == "workflow").values(content_type="workflow-v1"))
