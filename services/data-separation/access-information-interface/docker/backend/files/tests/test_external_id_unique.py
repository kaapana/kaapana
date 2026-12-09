"""
Guards that no two non-archived projects get the same external_id: incoming DICOM is
assigned to a project by it. No database: crud is replaced by an in-memory list.
"""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import HTTPException

FILES_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FILES_DIR))
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pw@localhost/db")
os.environ.setdefault("PLATFORM_PREFIX", "kaapana")
for module in ("kaapanapy", "kaapanapy.helper", "kaapanapy.logger", "kaapanapy.settings"):
    sys.modules.setdefault(module, MagicMock())

from app.projects import routes, schemas  # noqa: E402

ID_A = UUID("aaaaaaaa-0000-0000-0000-000000000000")
ID_B = UUID("bbbbbbbb-0000-0000-0000-000000000000")
ID_C = UUID("cccccccc-0000-0000-0000-000000000000")


def project(project_id, name, external_id, archived=False):
    return schemas.Project(
        id=project_id,
        name=name,
        description="d",
        external_id=external_id,
        is_archived=archived,
    )


@pytest.fixture
def projects():
    """Patch crud to serve these projects; the test fills the list."""
    items = []

    async def get_projects(session, project_id=None, **kwargs):
        return [p for p in items if project_id is None or p.id == project_id]

    with patch.object(routes.crud, "get_projects", get_projects), patch.object(
        routes.crud, "get_admin_project", AsyncMock(return_value=None)
    ), patch.object(
        routes.crud, "update_project", AsyncMock(side_effect=lambda s, i, u: items[0])
    ), patch.object(
        routes.crud, "set_project_archived", AsyncMock(return_value=None)
    ):
        yield items


def create(name, external_id):
    opensearch_helper = MagicMock()
    opensearch_helper.check_project_template_exists = AsyncMock(
        side_effect=RuntimeError("stop after the check")
    )
    body = schemas.CreateProject(name=name, description="d", external_id=external_id)
    return asyncio.run(
        routes.projects(
            body,
            session=MagicMock(),
            opensearch_helper=opensearch_helper,
            minio_helper=MagicMock(),
        )
    )


def create_conflicts(name, external_id) -> bool:
    """True if create refuses with 409; any other outcome means the check let it pass."""
    try:
        create(name, external_id)
    except HTTPException as e:
        return e.status_code == 409
    except RuntimeError:
        return False
    return False


def test_create_refuses_external_id_of_an_active_project(projects):
    projects.append(project(ID_A, "study-a", "STUDY1"))
    assert create_conflicts("study-b", "STUDY1")


@pytest.mark.parametrize(
    "existing, name, external_id",
    [
        (project(ID_A, "study-a", "STUDY1", archived=True), "study-b", "STUDY1"),
        (project(ID_A, "study-a", "STUDY1"), "study-a", "STUDY1"),  # same project again
        (project(ID_A, "study-a", "STUDY1"), "study-b", "STUDY2"),
        (project(ID_A, "study-a", ""), "study-b", ""),
    ],
)
def test_create_allows(projects, existing, name, external_id):
    projects.append(existing)
    assert not create_conflicts(name, external_id)


def update(project_id, external_id):
    return asyncio.run(
        routes.update_project(
            project_id,
            schemas.UpdateProject(name="study-a", description="d", external_id=external_id),
            session=MagicMock(),
            opensearch_helper=MagicMock(),
        )
    )


def test_edit_keeps_an_existing_duplicate_editable(projects):
    projects += [project(ID_A, "study-a", "STUDY1"), project(ID_B, "study-b", "STUDY1")]
    update(ID_A, "STUDY1")
    update(ID_A, "")  # the edit dialog sends an empty string to clear it


def test_edit_refuses_a_new_duplicate(projects):
    projects += [project(ID_A, "study-a", "STUDY1"), project(ID_B, "study-b", "STUDY2")]
    with pytest.raises(HTTPException) as e:
        update(ID_A, "STUDY2")
    assert e.value.status_code == 409


def test_unarchive_refuses_a_duplicate(projects):
    projects += [
        project(ID_A, "study-a", "STUDY1", archived=True),
        project(ID_B, "study-b", "STUDY1"),
        project(ID_C, "study-c", "STUDY3", archived=True),
    ]
    with pytest.raises(HTTPException) as e:
        asyncio.run(routes.unarchive_project(ID_A, session=MagicMock()))
    assert e.value.status_code == 409
    asyncio.run(routes.unarchive_project(ID_C, session=MagicMock()))
