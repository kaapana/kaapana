import json
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from v1.services import dispatch
from v1.services.content_install import reserve_location, uninstall_content
from v1.services.content_update import apply_content_changes
from v1.services.database import crud, models
from v1.services.dispatch.content import InstalledContent
from v1.services.dispatch.exceptions import ConsumerError, ContentAlreadyInstalledError
from v1.services.oci.models import Content, ExtensionManifest

EXTENSION_ID = uuid4()
LABELS = {
    "kaapana.immutable.extension.id": str(EXTENSION_ID),
    "kaapana.immutable.extension.content_name": "seg",
}


class FakeWorkflowApi:
    """Keeps workflows like the Workflow API: labels filter the list, a taken id answers 409."""

    def __init__(self) -> None:
        self.workflows: dict[str, dict] = {}
        self.lose_next_answer = False
        self.lookup_status = 200

    def add(self, labels: dict[str, str]) -> str:
        workflow_id = str(uuid4())
        self.workflows[workflow_id] = {
            "id": workflow_id,
            "labels": [{"key": key, "value": value} for key, value in labels.items()],
        }
        return f"/workflows/{workflow_id}"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            wanted = [tuple(label.split("=", 1)) for label in request.url.params.get_list("label")]
            matches = [
                workflow
                for workflow in self.workflows.values()
                if set(wanted) <= {(label["key"], label["value"]) for label in workflow["labels"]}
            ]
            return httpx.Response(self.lookup_status, json=matches)
        if request.method == "POST":
            workflow = json.loads(request.content)
            if workflow["id"] in self.workflows:
                return httpx.Response(409, json={"detail": "taken"})
            self.workflows[workflow["id"]] = workflow
            if self.lose_next_answer:
                self.lose_next_answer = False
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(201, json=workflow)
        workflow_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(204 if self.workflows.pop(workflow_id, None) else 404)


@pytest.fixture
def workflow_api(monkeypatch) -> FakeWorkflowApi:
    api = FakeWorkflowApi()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real_client(transport=httpx.MockTransport(api)))
    return api


def _manifest() -> ExtensionManifest:
    return ExtensionManifest(
        id=EXTENSION_ID,
        name="extension",
        version="1.0.0",
        contents=[Content(name="seg", contentType="workflow-v1", files=[])],
        dependencies=[],
    )


@pytest.fixture
def extension_path(tmp_path: Path) -> Path:
    content_dir = tmp_path / "seg"
    content_dir.mkdir()
    (content_dir / "workflow.json").write_text(json.dumps({"title": "Seg", "workflow_engine": "airflow"}))
    (content_dir / "workflow_definition.py").write_text("dag = 1")
    return tmp_path


async def _create_extension(session: AsyncSession, tag: str = "extension-v1.0.0") -> models.Extension:
    db_repository = await crud.create_registered_repository(
        session, name=f"repository-{tag}", description="", repository_url="https://example.com/oci", authentication=""
    )
    db_extension = await crud.create_extension(
        session, repository=db_repository, tag=tag, manifest=_manifest().model_dump(mode="json")
    )
    await crud.create_content(session, extension_id=db_extension.id, content_type="workflow-v1", name="seg")
    return await _reload(session, db_extension.id)


async def _reload(session: AsyncSession, extension_id: UUID) -> models.Extension:
    session.expire_all()
    db_extension = await crud.get_extension(session, extension_id=extension_id)
    assert db_extension is not None
    return db_extension


def _content(location: str | None = None) -> dispatch.Content:
    return dispatch.Content(name="seg", content_type="workflow-v1", extension_id=EXTENSION_ID, location=location)


async def test_find_installed_returns_location_and_version(workflow_api: FakeWorkflowApi):
    location = workflow_api.add({**LABELS, "kaapana.extension.version": "1.0.0"})
    workflow_api.add({**LABELS, "kaapana.immutable.extension.content_name": "other"})
    workflow_api.add({**LABELS, "kaapana.immutable.extension.id": str(uuid4())})

    assert await dispatch.dispatcher.find_installed(_content()) == [
        InstalledContent(location=location, extension_version="1.0.0")
    ]


async def test_install_uses_the_id_that_was_stored_before(
    session: AsyncSession, workflow_api: FakeWorkflowApi, extension_path: Path
):
    db_extension = await _create_extension(session)

    await apply_content_changes(session, db_extension, _manifest(), extension_path)

    [db_content] = (await _reload(session, db_extension.id)).contents
    [workflow_id] = workflow_api.workflows
    assert db_content.status == models.ContentStatus.INSTALLED
    assert db_content.location == f"/workflows/{workflow_id}"


async def test_retry_after_a_lost_answer_leaves_one_workflow(
    session: AsyncSession, workflow_api: FakeWorkflowApi, extension_path: Path
):
    db_extension = await _create_extension(session)
    workflow_api.lose_next_answer = True
    with pytest.raises(ExceptionGroup):
        await apply_content_changes(session, db_extension, _manifest(), extension_path)

    db_extension = await _reload(session, db_extension.id)
    [lost_id] = workflow_api.workflows
    assert db_extension.contents[0].status == models.ContentStatus.INSTALLATION_FAILED
    assert db_extension.contents[0].location == f"/workflows/{lost_id}"

    await apply_content_changes(session, db_extension, _manifest(), extension_path)

    [db_content] = (await _reload(session, db_extension.id)).contents
    [workflow_id] = workflow_api.workflows
    assert workflow_id != lost_id
    assert (db_content.status, db_content.location) == (models.ContentStatus.INSTALLED, f"/workflows/{workflow_id}")


async def test_an_entry_of_another_content_is_kept_and_blocks_the_install(
    session: AsyncSession, workflow_api: FakeWorkflowApi
):
    location = workflow_api.add(LABELS)
    other = await _create_extension(session, "other-v1.0.0")
    await crud.update_content(session, content_id=other.contents[0].id, location=location)
    db_extension = await _create_extension(session)

    with pytest.raises(ContentAlreadyInstalledError, match=location):
        await reserve_location(session, db_extension.contents[0].id, _content())

    await uninstall_content(session, db_extension.contents[0].id, _content())
    assert len(workflow_api.workflows) == 1


async def test_failed_lookup_stops_the_install(
    session: AsyncSession, workflow_api: FakeWorkflowApi, extension_path: Path
):
    db_extension = await _create_extension(session)
    workflow_api.lookup_status = 503

    with pytest.raises(ExceptionGroup) as error:
        await apply_content_changes(session, db_extension, _manifest(), extension_path)

    assert isinstance(error.value.exceptions[0], ConsumerError)
    assert workflow_api.workflows == {}


@pytest.mark.parametrize("location_is_known", [True, False])
async def test_uninstall_removes_the_entry_and_leftovers(
    session: AsyncSession, workflow_api: FakeWorkflowApi, location_is_known: bool
):
    location = workflow_api.add(LABELS)
    workflow_api.add(LABELS)
    db_extension = await _create_extension(session)

    await uninstall_content(session, db_extension.contents[0].id, _content(location if location_is_known else None))

    assert workflow_api.workflows == {}
