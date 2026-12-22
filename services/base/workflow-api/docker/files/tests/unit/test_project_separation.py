"""
Unit tests for the separation of workflow runs by project.

Covers:
- GET /v1/workflow-runs lists only the runs of the project in the `Project` header.
- Every route of a single run answers 404 for a run of another project and leaves the run unchanged.
- Every route of a run answers 400 without a valid `Project` header.
"""

import json
import sys
from pathlib import Path

import pytest
from app import crud, models, schemas
from app.adapters.adapters.dummy_adapter import DummyAdapter
from app.main import app
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent))

from test_workflow_cleanup import (  # noqa: E402,F401
    _make_workflow_and_run,
    _patch_get_async_db_for_cleanup,
    _reset_dummy_adapter_state,
)
from test_workflow_run_actions import _add_task_run  # noqa: E402

RUN_ROUTES = sorted(
    (method, route.path)
    for route in app.routes
    if "{workflow_run_id}" in route.path
    for method in route.methods - {"HEAD", "OPTIONS"}
)


async def _make_finished_run(session: AsyncSession, project_id: str | None) -> models.WorkflowRun:
    run = await _make_workflow_and_run(
        session,
        lifecycle=schemas.WorkflowRunStatus.ERROR,
        external_id=f"ext::{project_id}",
        project_id=project_id,
    )
    await _add_task_run(session, run)
    await session.refresh(run)
    return run


def test_all_routes_of_a_run_are_covered():
    assert len(RUN_ROUTES) == 8


@pytest.mark.asyncio
async def test_list_returns_only_the_runs_of_the_project(session: AsyncSession, client: AsyncClient):
    own = await _make_finished_run(session, "test-id")
    other = await _make_finished_run(session, "other-id")
    await _make_finished_run(session, None)

    own_list = await client.get("/v1/workflow-runs")
    other_list = await client.get("/v1/workflow-runs", headers={"Project": json.dumps({"id": "other-id"})})

    assert [run["id"] for run in own_list.json()] == [own.id]
    assert [run["id"] for run in other_list.json()] == [other.id]


@pytest.mark.asyncio
async def test_runs_of_other_projects_do_not_use_up_the_limit_of_the_list(session: AsyncSession, client: AsyncClient):
    own = await _make_finished_run(session, "test-id")
    other = await _make_finished_run(session, "other-id")
    session.add_all(
        models.WorkflowRun(
            workflow_revision_id=other.workflow_revision_id,
            lifecycle_status=schemas.WorkflowRunStatus.ERROR,
            labels=list(other.labels),
        )
        for _ in range(100)
    )
    await session.commit()

    response = await client.get("/v1/workflow-runs")

    assert [run["id"] for run in response.json()] == [own.id]


@pytest.mark.parametrize("project_id", ["other-id", None])
@pytest.mark.parametrize("method,path", RUN_ROUTES)
@pytest.mark.asyncio
async def test_run_outside_the_project_is_not_found(
    session: AsyncSession, client: AsyncClient, method: str, path: str, project_id: str | None
):
    run = await _make_finished_run(session, project_id)
    run_id, external_id = run.id, run.external_id
    url = path.format(workflow_run_id=run_id, task_run_id=run.task_runs[0].id)

    response = await client.request(method, url)

    assert response.status_code == 404
    assert response.json() == {"detail": "Workflow run not found"}
    session.expire_all()
    unchanged = await crud.get_workflow_run(session, filters={"id": run_id})
    assert unchanged.lifecycle_status == schemas.WorkflowRunStatus.ERROR
    assert unchanged.cleanup_status == schemas.CleanupStatus.NOT_REQUIRED
    assert not DummyAdapter.was_cleaned(external_id)
    assert not DummyAdapter.was_deleted(external_id)


@pytest.mark.parametrize("header", [None, "not-json", "[]", "{}", '{"id": ""}', '{"id": 1}'])
@pytest.mark.parametrize("method,path", [("GET", "/v1/workflow-runs"), *RUN_ROUTES])
@pytest.mark.asyncio
async def test_missing_or_invalid_project_header_answers_400(
    client: AsyncClient, method: str, path: str, header: str | None
):
    client.headers.pop("Project")
    headers = {} if header is None else {"Project": header}

    response = await client.request(method, path.format(workflow_run_id=1, task_run_id=1), headers=headers)

    assert response.status_code == 400
