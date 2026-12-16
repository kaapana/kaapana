import importlib.util
import json
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from v1.services.database.models import Base
from v1.services.oci.models import ExtensionManifest

MIGRATION = Path(__file__).parent.parent / "alembic" / "versions" / "v0_8_0_e7a24b8d5c13.py"
EXTENSION_ID = uuid.uuid4()


def _load_migration():
    spec = importlib.util.spec_from_file_location("describe_extensions_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _old_manifest() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "name": "my-extension",
        "version": "1.0.0",
        "contents": [
            {"name": "seg", "contentType": "workflow-v1", "files": []},
            {"name": "other", "contentType": "chart", "files": []},
        ],
        "dependencies": [],
    }


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO extensions (id, repository_name, repository_url, tag, manifest, pending_update, status, created_at, updated_at) "
                "VALUES (:id, 'repo', 'http://repo', 'v1', :manifest, :pending, 'installed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {
                "id": EXTENSION_ID.hex,
                "manifest": json.dumps(_old_manifest()),
                "pending": json.dumps({"tag": "v2", "manifest": _old_manifest()}),
            },
        )
        conn.execute(
            sa.text(
                "INSERT INTO contents (id, extension_id, name, content_type, status, created_at, updated_at) "
                "VALUES (:id, :extension_id, 'seg', 'workflow-v1', 'installed', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": uuid.uuid4().hex, "extension_id": EXTENSION_ID.hex},
        )
        yield conn


def _run(connection, direction: str) -> None:
    module = _load_migration()
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, direction)()


def _stored(connection) -> tuple[dict, dict, str]:
    manifest, pending = connection.execute(sa.text("SELECT manifest, pending_update FROM extensions")).one()
    content_type = connection.execute(sa.text("SELECT content_type FROM contents")).scalar_one()
    return json.loads(manifest), json.loads(pending), content_type


def test_upgrade_describes_manifests_and_renames_the_content_type(connection):
    _run(connection, "upgrade")

    manifest, pending, content_type = _stored(connection)
    for migrated in (manifest, pending["manifest"]):
        ExtensionManifest(**migrated)
        assert migrated["displayName"] == "my-extension"
        assert migrated["description"] == "No description available."
        assert migrated["maturity"] == "experimental"
        assert [content["contentType"] for content in migrated["contents"]] == ["workflow", "chart"]
    assert pending["tag"] == "v2"
    assert content_type == "workflow"


def test_upgrade_can_run_twice(connection):
    _run(connection, "upgrade")
    _run(connection, "upgrade")

    manifest, _, _ = _stored(connection)
    assert manifest["displayName"] == "my-extension"


def test_downgrade_restores_the_content_type(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    manifest, pending, content_type = _stored(connection)
    assert [content["contentType"] for content in manifest["contents"]] == ["workflow-v1", "chart"]
    assert pending["manifest"]["contents"][0]["contentType"] == "workflow-v1"
    assert content_type == "workflow-v1"
