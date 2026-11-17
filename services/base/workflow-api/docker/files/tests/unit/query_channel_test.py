"""workflow-api is Data-API-agnostic: a `query` channel is just a parameter whose
value (a JSON entity-ID list the frontend resolved) flows to the task env like any
other parameter. There is no server-side freeze and no Data API client."""

import inspect
import json
import uuid
from datetime import datetime, timezone

import pytest
from app import models, schemas
from app.adapters.adapters.airflow_adapter import AirflowPluginAdapter


def _query_ui_form(**overrides) -> dict:
    base = {"type": "query", "title": "Channel", "description": "d", "required": True}
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_query_channel_value_flows_to_task_env_like_any_param(monkeypatch):
    adapter = AirflowPluginAdapter()
    captured: dict = {}

    async def _fake_tasks(workflow):
        return []

    async def _fake_request(method, path, json=None):
        captured["payload"] = json
        return {"dag_run_id": "run-123"}

    async def _fake_fetch_project(project_id):
        return {"id": project_id}

    monkeypatch.setattr(adapter, "get_workflow_tasks", _fake_tasks)
    monkeypatch.setattr(adapter, "_request", _fake_request)
    monkeypatch.setattr(adapter, "_fetch_project", _fake_fetch_project)
    monkeypatch.setattr(adapter, "_get_dag_id_from_workflow", lambda title, increment: "dag-x", raising=True)

    run = schemas.WorkflowRun(
        id=1,
        external_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        lifecycle_status=schemas.WorkflowRunStatus.CREATED,
        workflow=schemas.WorkflowRef(id=uuid.uuid4(), title="w", increment=1),
        workflow_parameters=[
            # A query channel: the FE resolved the selection to this JSON ID list.
            schemas.WorkflowParameter(
                task_title="download_model",
                env_variable_name="INPUT_ENTITY_IDS",
                ui_form=_query_ui_form(default=json.dumps(["e1", "e2"])),
            ),
            # An ordinary scalar param flows the same way.
            schemas.WorkflowParameter(
                task_title="train",
                env_variable_name="EPOCHS",
                ui_form={
                    "type": "int",
                    "title": "Epochs",
                    "description": "d",
                    "default": 5,
                },
            ),
        ],
    )

    await adapter.submit_workflow_run(run, project_id="proj-1")

    task_form = captured["payload"]["conf"]["task_form"]
    dl_env = task_form["download_model"]["env"]
    matching = [e for e in dl_env if e["name"] == "INPUT_ENTITY_IDS"]
    assert len(matching) == 1
    # The frozen ID list travels verbatim as the env value (JSON string).
    assert matching[0]["value"] == json.dumps(["e1", "e2"])

    train_env = task_form["train"]["env"]
    assert any(e["name"] == "EPOCHS" and e["value"] == "5" for e in train_env)


def test_query_ui_form_cardinality_defaults_to_multiple():
    form = schemas.QueryUIForm(**_query_ui_form())
    assert form.cardinality == "multiple"


def test_query_ui_form_accepts_single_cardinality():
    form = schemas.QueryUIForm(**_query_ui_form(cardinality="single"))
    assert form.cardinality == "single"


def test_query_ui_form_rejects_unknown_cardinality():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        schemas.QueryUIForm(**_query_ui_form(cardinality="some"))


def test_query_ui_form_display_fields_default_empty():
    form = schemas.QueryUIForm(**_query_ui_form())
    assert form.display_fields == []


def test_query_ui_form_accepts_display_fields():
    fields = ["metadata.model.name", "metadata.provenance.created_at"]
    form = schemas.QueryUIForm(**_query_ui_form(display_fields=fields))
    assert form.display_fields == fields


# A query parameter as stored before selected_query/selected_dataset_id were dropped.
LEGACY_QUERY_PARAM = {
    "task_title": "train",
    "env_variable_name": "INPUT_ENTITY_IDS",
    "ui_form": _query_ui_form(
        help=None,
        default=None,
        constraint_query={"type": "filter", "field": "metadata.series.modality", "op": "eq", "value": "SEG"},
        dataset=True,
        cardinality="multiple",
        display_fields=[],
        selected_query=None,
        selected_dataset_id="ds-1",
    ),
}


@pytest.mark.asyncio
async def test_rows_stored_with_dropped_query_fields_still_load(session, client):
    workflow = models.Workflow(
        title="legacy",
        workflow_engine="dummy",
        revisions=[models.WorkflowRevision(increment=1, definition="d", workflow_parameters=[LEGACY_QUERY_PARAM])],
    )
    session.add(workflow)
    await session.flush()
    session.add(
        models.WorkflowRun(workflow_revision_id=workflow.revisions[0].id, workflow_parameters=[LEGACY_QUERY_PARAM])
    )
    await session.commit()

    for path in [
        "/v1/workflows",
        f"/v1/workflows/{workflow.id}",
        f"/v1/workflows/{workflow.id}/revisions",
        "/v1/workflow-runs",
    ]:
        response = await client.get(path)
        assert response.status_code == 200, (path, response.text)
        assert '"constraint_query"' in response.text and "selected_" not in response.text, path


@pytest.mark.asyncio
async def test_workflow_json_with_dropped_query_fields_still_installs(client):
    payload = {
        "title": "legacy",
        "definition": "d",
        "workflow_engine": "dummy",
        "workflow_parameters": [LEGACY_QUERY_PARAM],
    }
    response = await client.post("/v1/workflows", json=payload)
    assert response.status_code == 201, response.text
    assert "selected_" not in response.text


def test_workflow_run_service_has_no_data_api_coupling():
    """The Data API freeze + client were removed entirely."""
    from app.api.v1.services import workflow_run_service as wrs

    src = inspect.getsource(wrs)
    assert "DataClient" not in src
    assert "data_api" not in src
    assert "DATA_API_URL" not in src
    assert not hasattr(wrs, "_freeze_input_channels")
    assert not hasattr(wrs, "_effective_where")
