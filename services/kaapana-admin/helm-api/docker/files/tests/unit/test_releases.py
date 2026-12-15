import io
import json
import tarfile
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from app.aii import AiiError, AiiProject
from app.dependencies import get_aii, get_helm
from app.helm import HelmError, HelmResult
from app.main import app
from app.models import Chart, Release
from sqlalchemy import select

pytestmark = pytest.mark.asyncio

EXAMPLE_DIR = Path(__file__).resolve().parent.parent / "examples/jupyterlab/helm-chart-content"
PROJECT_ID = uuid4()
NAMESPACE = "site-a-project-12345678"


class FakeHelm:
    def __init__(self):
        self.dry_run_result = HelmResult(ok=True, message="")
        self.install_result = HelmResult(ok=True, message="")
        self.calls = []

    async def dry_run(self, release, chart, namespace, *, values_file=None, timeout_s=60):
        self._record("dry_run", release, chart, namespace, values_file)
        return self.dry_run_result

    async def install(self, release, chart, namespace, *, values_file=None, timeout_s=300):
        self._record("install", release, chart, namespace, values_file)
        return self.install_result

    def _record(self, method, release, chart, namespace, values_file):
        self.calls.append(
            {
                "method": method,
                "release": release,
                "namespace": namespace,
                "chart_files": sorted(path.relative_to(chart).as_posix() for path in chart.rglob("*")),
                "chart_dir": chart,
                "values": yaml.safe_load(values_file.read_text()),
            }
        )


class FakeAii:
    def __init__(self):
        self.projects = {PROJECT_ID: AiiProject(namespace=NAMESPACE, is_archived=False)}
        self.error = None

    async def get_project(self, project_id):
        if self.error:
            raise self.error
        return self.projects.get(project_id)


@pytest.fixture
def helm(client, monkeypatch):
    fake_helm = FakeHelm()
    monkeypatch.setitem(app.dependency_overrides, get_helm, lambda: fake_helm)
    return fake_helm


@pytest.fixture
def aii(client, monkeypatch):
    fake_aii = FakeAii()
    monkeypatch.setitem(app.dependency_overrides, get_aii, lambda: fake_aii)
    return fake_aii


def example_content(**changes):
    content = json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text())
    content.update(changes)
    return content


def pack(content):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        content_bytes = json.dumps(content).encode()
        entry = tarfile.TarInfo("helm-chart-content.json")
        entry.size = len(content_bytes)
        tar.addfile(entry, io.BytesIO(content_bytes))
        tar.add(EXAMPLE_DIR / "chart", arcname="chart")
    return buffer.getvalue()


async def add_chart(database, chart_id="jupyterlab", **changes):
    content = example_content(**changes)
    async with database() as db:
        db.add(
            Chart(
                id=chart_id,
                name=content["name"],
                version=content["version"],
                content=content,
                chart_archive=pack(content),
            )
        )
        await db.commit()


async def stored_releases(database):
    async with database() as db:
        return list(await db.scalars(select(Release).order_by(Release.installed_at)))


async def install(client, **changes):
    request = {"chart_id": "jupyterlab", "name": "my-notebook", "project_id": str(PROJECT_ID), "parameters": {}}
    request.update(changes)
    return await client.post("/v1/releases", json=request)


async def test_a_release_is_installed(client, database, helm, aii):
    await add_chart(database)

    response = await install(client, parameters={"dataFolder": "/data", "memory": 16})

    assert response.status_code == 201
    release = response.json()
    assert response.headers["Location"] == f"/v1/releases/{release['id']}"
    assert release["chart_id"] == "jupyterlab"
    assert release["name"] == "my-notebook"
    assert release["helm_release_name"] == f"jupyterlab-{release['id'][:8]}"
    assert release["namespace"] == NAMESPACE
    assert release["parameters"] == {"dataFolder": "/data", "memory": 16}
    assert release["project_id"] == str(PROJECT_ID)
    assert release["failure_reason"] is None
    [row] = await stored_releases(database)
    assert str(row.id) == release["id"]
    assert row.parameters == {"dataFolder": "/data", "memory": 16}
    assert row.failure_reason is None


async def test_helm_gets_the_release_the_namespace_and_the_values(client, database, helm, aii):
    await add_chart(database)

    release = (await install(client, parameters={"dataFolder": "/data", "memory": 16})).json()

    assert [call["method"] for call in helm.calls] == ["dry_run", "install"]
    for call in helm.calls:
        assert call["release"] == release["helm_release_name"]
        assert call["namespace"] == NAMESPACE
        assert call["chart_files"] == ["Chart.yaml", "templates", "templates/configmap.yaml", "values.yaml"]
        assert call["values"] == {
            "data": {"projectFolder": "/data"},
            "resources": {"limits": {"memory": 16}},
            "global": {
                "kaapana": {
                    "release": {"id": release["id"], "name": "my-notebook"},
                    "project": {"id": str(PROJECT_ID), "namespace": NAMESPACE},
                }
            },
        }
    assert not helm.calls[0]["chart_dir"].exists()


async def test_a_parameter_without_a_value_gets_its_default(client, database, helm, aii):
    await add_chart(database)

    response = await install(client)

    assert response.status_code == 201
    assert response.json()["parameters"] == {}
    assert helm.calls[0]["values"]["data"] == {"projectFolder": "/"}
    assert helm.calls[0]["values"]["resources"] == {"limits": {"memory": 8}}


async def test_the_values_of_the_platform_win_over_a_parameter(client, database, helm, aii):
    parameter = {
        "key": "release",
        "label": "Release",
        "type": "string",
        "chart_value": "global.kaapana.release.name",
    }
    await add_chart(database, parameters=[parameter])

    await install(client, parameters={"release": "other"})

    assert helm.calls[0]["values"]["global"]["kaapana"]["release"]["name"] == "my-notebook"


async def test_the_helm_release_name_has_at_most_53_characters(client, database, helm, aii):
    await add_chart(database, name="a" * 40 + "-" + "b" * 30)

    release = (await install(client)).json()

    assert len(release["helm_release_name"]) == 53
    assert release["helm_release_name"].endswith(f"-{release['id'][:8]}")


async def test_an_unknown_chart_answers_409(client, database, helm, aii):
    response = await install(client, chart_id="unknown")

    assert response.status_code == 409
    assert "unknown" in response.json()["detail"]
    assert helm.calls == []


async def test_a_chart_that_is_not_multi_deployable_is_installed_once_per_project(client, database, helm, aii):
    await add_chart(database, multi_deployable=False)
    other_project_id = uuid4()
    aii.projects[other_project_id] = AiiProject(namespace="site-a-project-87654321", is_archived=False)

    first = await install(client)
    second = await install(client, name="second-notebook")
    other_project = await install(client, project_id=str(other_project_id))

    assert [first.status_code, second.status_code, other_project.status_code] == [201, 409, 201]
    assert len(await stored_releases(database)) == 2
    assert len(helm.calls) == 4


async def test_a_multi_deployable_chart_is_installed_several_times(client, database, helm, aii):
    await add_chart(database, multi_deployable=True)

    responses = [await install(client, name=f"notebook-{number}") for number in range(3)]

    assert [response.status_code for response in responses] == [201, 201, 201]
    assert len({response.json()["helm_release_name"] for response in responses}) == 3


async def test_the_limit_counts_all_charts_with_the_same_content_name(client, database, helm, aii):
    await add_chart(database, chart_id="jupyterlab-4.3.0", multi_deployable=False)
    await add_chart(database, chart_id="jupyterlab-4.4.0", multi_deployable=False, version="4.4.0")

    first = await install(client, chart_id="jupyterlab-4.3.0")
    second = await install(client, chart_id="jupyterlab-4.4.0", name="second-notebook")

    assert [first.status_code, second.status_code] == [201, 409]


async def test_a_taken_name_answers_409_in_the_same_project_only(client, database, helm, aii):
    await add_chart(database, multi_deployable=True)
    other_project_id = uuid4()
    aii.projects[other_project_id] = AiiProject(namespace="site-a-project-87654321", is_archived=False)

    first = await install(client)
    same_project = await install(client)
    other_project = await install(client, project_id=str(other_project_id))

    assert [first.status_code, same_project.status_code, other_project.status_code] == [201, 409, 201]
    assert "my-notebook" in same_project.json()["detail"]


@pytest.mark.parametrize(
    ("parameters", "problem"),
    [
        ({"other": 1}, "other"),
        ({"dataFolder": ""}, "dataFolder"),
        ({"memory": "8"}, "memory"),
        ({"memory": True}, "memory"),
        ({"memory": 1}, "below 2"),
        ({"memory": 65}, "above 64"),
        ({"dataFolder": 3}, "dataFolder"),
    ],
)
async def test_a_parameter_that_does_not_fit_the_chart_answers_400(client, database, helm, aii, parameters, problem):
    await add_chart(database)

    response = await install(client, parameters=parameters)

    assert response.status_code == 400
    assert problem in response.json()["detail"]
    assert helm.calls == []
    assert await stored_releases(database) == []


async def test_a_required_parameter_without_a_default_must_be_set(client, database, helm, aii):
    parameter = {"key": "token", "label": "Token", "type": "string", "required": True, "chart_value": "data.token"}
    await add_chart(database, parameters=[parameter])

    missing = await install(client)
    given = await install(client, parameters={"token": "abc"})

    assert missing.status_code == 400
    assert "token" in missing.json()["detail"]
    assert given.status_code == 201


@pytest.mark.parametrize(
    ("parameter", "value", "status_code"),
    [
        ({"type": "string", "pattern": "^[a-z]+$"}, "abc", 201),
        ({"type": "string", "pattern": "^[a-z]+$"}, "abc1", 400),
        ({"type": "string", "pattern": "[a-z]+"}, "abc", 201),
        ({"type": "string", "pattern": "[a-z]+"}, "abc1!", 400),
        ({"type": "string", "pattern": "("}, "abc", 400),
        ({"type": "boolean"}, True, 201),
        ({"type": "boolean"}, "true", 400),
        ({"type": "choice", "choices": [{"value": "small", "label": "Small"}]}, "small", 201),
        ({"type": "choice", "choices": [{"value": "small", "label": "Small"}]}, "large", 400),
    ],
)
async def test_the_value_must_fit_the_type_of_its_parameter(client, database, helm, aii, parameter, value, status_code):
    declaration = {"key": "setting", "label": "Setting", "chart_value": "data.projectFolder", **parameter}
    await add_chart(database, parameters=[declaration])

    response = await install(client, parameters={"setting": value})

    assert response.status_code == status_code


async def test_a_rejected_dry_run_answers_400_and_stores_nothing(client, database, helm, aii):
    await add_chart(database)
    helm.dry_run_result = HelmResult(ok=False, message="Error: template is invalid")

    response = await install(client)

    assert response.status_code == 400
    assert "Error: template is invalid" in response.json()["detail"]
    assert [call["method"] for call in helm.calls] == ["dry_run"]
    assert await stored_releases(database) == []


async def test_an_install_that_helm_rejects_keeps_the_release_with_the_message(client, database, helm, aii):
    await add_chart(database)
    helm.install_result = HelmResult(ok=False, message="Error: cluster unreachable")

    response = await install(client)

    assert response.status_code == 201
    assert response.json()["failure_reason"] == "Error: cluster unreachable"
    [row] = await stored_releases(database)
    assert row.failure_reason == "Error: cluster unreachable"


async def test_the_messages_of_helm_do_not_show_the_temporary_folder(client, database, helm, aii):
    await add_chart(database)

    async def dry_run(release, chart, namespace, *, values_file=None, timeout_s=60):
        return HelmResult(ok=False, message=f"Error: see {chart.parent}/chart/templates/a.yaml")

    helm.dry_run = dry_run

    response = await install(client)

    assert response.json()["detail"].endswith("Error: see chart/templates/a.yaml")


async def test_an_unknown_project_answers_404(client, database, helm, aii):
    await add_chart(database)
    unknown_project_id = uuid4()

    response = await install(client, project_id=str(unknown_project_id))

    assert response.status_code == 404
    assert str(unknown_project_id) in response.json()["detail"]
    assert helm.calls == []


async def test_an_archived_project_answers_409(client, database, helm, aii):
    await add_chart(database)
    aii.projects[PROJECT_ID] = AiiProject(namespace=NAMESPACE, is_archived=True)

    response = await install(client)

    assert response.status_code == 409
    assert "archived" in response.json()["detail"]
    assert helm.calls == []
    assert await stored_releases(database) == []


async def test_a_dry_run_that_helm_cannot_run_answers_502_and_stores_nothing(client, database, helm, aii):
    await add_chart(database)

    async def dry_run(release, chart, namespace, *, values_file=None, timeout_s=60):
        raise HelmError("the helm binary is missing")

    helm.dry_run = dry_run

    response = await install(client)

    assert response.status_code == 502
    assert "the helm binary is missing" in response.json()["detail"]
    assert await stored_releases(database) == []


async def test_an_install_that_helm_cannot_run_keeps_the_release_with_the_message(client, database, helm, aii):
    await add_chart(database)

    async def install_that_fails(release, chart, namespace, *, values_file=None, timeout_s=300):
        raise HelmError("helm timed out")

    helm.install = install_that_fails

    response = await install(client)

    assert response.status_code == 201
    assert response.json()["failure_reason"] == "helm timed out"
    [row] = await stored_releases(database)
    assert row.failure_reason == "helm timed out"


async def test_an_unreadable_aii_answers_502(client, database, helm, aii):
    await add_chart(database)
    aii.error = AiiError("AII cannot be reached")

    response = await install(client)

    assert response.status_code == 502
    assert response.json() == {"detail": "AII cannot be reached"}
    assert helm.calls == []


async def test_the_parameters_are_checked_before_the_project_is_read(client, database, helm, aii):
    await add_chart(database)

    response = await install(client, project_id=str(uuid4()), parameters={"memory": "8"})

    assert response.status_code == 400


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "ab"},
        {"name": "a" * 31},
        {"name": "My notebook"},
        {"name": "1notebook"},
        {"name": "notebook-"},
        {"project_id": "not-a-uuid"},
        {"parameters": {"memory": [8]}},
        {"parameters": {"memory": 1.5}},
        {"unknown_field": 1},
    ],
)
async def test_a_malformed_request_answers_422(client, database, helm, aii, changes):
    await add_chart(database)

    response = await install(client, **changes)

    assert response.status_code == 422
    assert helm.calls == []
