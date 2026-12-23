import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.aii import AiiError
from app.config import settings
from app.helm import HelmError, HelmFailureReason, HelmReleaseState, HelmReleaseStatus, HelmResult
from app.models import Chart, Release
from sqlalchemy import select

from tests.fake_aii import NAMESPACE, PROJECT
from tests.helpers import EXAMPLE_DIR, pack_folder

pytestmark = pytest.mark.asyncio

PROJECT_ID = uuid4()


def example_content(**changes):
    content = json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text())
    content.update(changes)
    return content


async def add_chart(database, chart_id="jupyterlab", **changes):
    content = example_content(**changes)
    async with database() as db:
        db.add(
            Chart(
                id=chart_id,
                name=content["name"],
                version=content["version"],
                content=content,
                chart_archive=pack_folder(),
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
    assert release["chart_id"] == "jupyterlab"
    assert release["name"] == "my-notebook"
    assert release["helm_release_name"] == f"jupyterlab-{release['id'][:8]}"
    assert release["namespace"] == NAMESPACE
    assert release["parameters"] == {"dataFolder": "/data", "memory": 16}
    assert release["project_id"] == str(PROJECT_ID)
    [row] = await stored_releases(database)
    assert str(row.id) == release["id"]
    assert row.parameters == {"dataFolder": "/data", "memory": 16}


async def test_helm_gets_the_release_the_namespace_and_the_values(client, database, helm, aii):
    await add_chart(database)

    release = (await install(client, parameters={"dataFolder": "/data", "memory": 16})).json()

    assert [call.method for call in helm.calls] == ["dry_run", "install"]
    for call in helm.calls:
        assert call.release == release["helm_release_name"]
        assert call.namespace == NAMESPACE
        assert call.chart_files == ["Chart.yaml", "templates", "templates/configmap.yaml", "values.yaml"]
        assert call.values == {
            "data": {"projectFolder": "/data"},
            "resources": {"limits": {"memory": 16}},
            "global": {
                "registry_url": "registry.example",
                "project_id": str(PROJECT_ID),
                "project_name": "lung-ct",
                "project_short_id": "12345678",
                "project_namespace": NAMESPACE,
                "kaapana": {
                    "release": {"id": release["id"], "name": "my-notebook"},
                    "chart": {"id": "jupyterlab", "version": "4.3.0"},
                    "project": {
                        "id": str(PROJECT_ID),
                        "short_id": "12345678",
                        "namespace": NAMESPACE,
                        "bucket": "project-12345678",
                    },
                    "namespaces": {"services": "services", "admin": "admin"},
                    "url_path": f"/applications/project/{PROJECT_ID}/release/{release['helm_release_name']}",
                    "hostname": "kaapana.example",
                    "registry_url": "registry.example",
                    "build_version": "0.7.0",
                    "pull_policy": "IfNotPresent",
                    "image_pull_secret": "registry-secret",
                    "platform_prefix": "site-a",
                    "internal_cidrs": ["10.1.0.0/16"],
                },
            },
        }
    assert not helm.calls[0].chart.exists()


async def test_a_parameter_without_a_value_gets_its_default(client, database, helm, aii):
    await add_chart(database)

    response = await install(client)

    assert response.status_code == 201
    assert response.json()["parameters"] == {}
    assert helm.calls[0].values["data"] == {"projectFolder": "/"}
    assert helm.calls[0].values["resources"] == {"limits": {"memory": 8}}


async def test_two_parameters_can_set_values_below_the_same_parent(client, database, helm, aii):
    parameters = [
        {"key": key, "label": key, "type": "integer", "chart_value": f"resources.limits.{key}"}
        for key in ("cpu", "memory")
    ]
    await add_chart(database, parameters=parameters)

    await install(client, parameters={"cpu": 2, "memory": 4})

    assert helm.calls[0].values["resources"] == {"limits": {"cpu": 2, "memory": 4}}


async def test_a_parameter_can_set_a_value_beside_the_old_values_of_the_platform(client, database, helm, aii):
    parameter = {"key": "prefix", "label": "Prefix", "type": "string", "chart_value": "global.minio_prefix"}
    await add_chart(database, parameters=[parameter])

    await install(client, parameters={"prefix": "/images"})

    assert helm.calls[0].values["global"]["minio_prefix"] == "/images"
    assert helm.calls[0].values["global"]["registry_url"] == "registry.example"


async def test_a_list_of_the_user_replaces_the_default_list(client, database, helm, aii):
    parameter = {
        "key": "tasks",
        "label": "Tasks",
        "type": "list",
        "items": {"type": "choice", "choices": [{"value": value, "label": value} for value in ("organs", "bones")]},
        "default": ["organs", "bones"],
        "chart_value": "tasks",
    }
    await add_chart(database, parameters=[parameter])

    response = await install(client, parameters={"tasks": ["bones"]})

    assert response.json()["parameters"] == {"tasks": ["bones"]}
    assert helm.calls[0].values["tasks"] == ["bones"]
    [row] = await stored_releases(database)
    assert row.parameters == {"tasks": ["bones"]}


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


async def test_charts_with_the_same_content_name_do_not_share_the_limit(client, database, helm, aii):
    await add_chart(database, chart_id="jupyterlab-4.3.0", multi_deployable=False)
    await add_chart(database, chart_id="jupyterlab-4.4.0", multi_deployable=False, version="4.4.0")

    first = await install(client, chart_id="jupyterlab-4.3.0")
    second = await install(client, chart_id="jupyterlab-4.4.0")

    assert [first.status_code, second.status_code] == [201, 201]


async def test_two_releases_of_a_project_can_have_the_same_name(client, database, helm, aii):
    await add_chart(database, multi_deployable=True)

    responses = [await install(client, name="My notebook") for _ in range(2)]

    assert [response.status_code for response in responses] == [201, 201]
    assert [response.json()["name"] for response in responses] == ["My notebook", "My notebook"]
    assert len({response.json()["helm_release_name"] for response in responses}) == 2


@pytest.mark.parametrize(
    ("parameters", "problem"),
    [
        ({"other": 1}, "other"),
        ({"dataFolder": ""}, "dataFolder"),
        ({"memory": "8"}, "memory"),
        ({"memory": True}, "memory"),
        ({"memory": [8]}, "memory"),
        ({"memory": 1}, "greater than or equal to 2"),
        ({"memory": 65}, "less than or equal to 64"),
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


async def test_a_rejected_dry_run_answers_400_and_stores_nothing(client, database, helm, aii):
    await add_chart(database)
    helm.results["dry_run"] = HelmResult(
        ok=False, message="Error: template is invalid", reason=HelmFailureReason.UNKNOWN
    )

    response = await install(client)

    assert response.status_code == 400
    assert "Error: template is invalid" in response.json()["detail"]
    assert [call.method for call in helm.calls] == ["dry_run"]
    assert await stored_releases(database) == []


@pytest.mark.parametrize(
    ("reason", "status_code"),
    [
        (HelmFailureReason.INVALID_VALUES, 400),
        (HelmFailureReason.INVALID_OBJECT, 400),
        (HelmFailureReason.UNKNOWN, 400),
        (HelmFailureReason.OBJECT_EXISTS, 409),
        (HelmFailureReason.CLUSTER_UNREACHABLE, 503),
        (HelmFailureReason.NO_PERMISSION, 503),
    ],
)
async def test_the_reason_of_a_rejected_dry_run_decides_the_status_code(
    client, database, helm, aii, reason, status_code
):
    await add_chart(database)
    helm.results["dry_run"] = HelmResult(ok=False, message="Error: refused", reason=reason)

    response = await install(client)

    assert response.status_code == status_code
    assert "Error: refused" in response.json()["detail"]
    assert await stored_releases(database) == []


async def test_a_stored_chart_that_does_not_fit_the_limits_any_more_answers_500(
    client, database, helm, aii, monkeypatch
):
    await add_chart(database)
    monkeypatch.setattr(settings, "MAX_CHART_FILE_ENTRIES", 1)

    response = await install(client)

    assert response.status_code == 500
    assert "jupyterlab" in response.json()["detail"]
    assert helm.calls == []


@pytest.mark.parametrize(
    ("reason", "status_code"),
    [(HelmFailureReason.NAMESPACE_NOT_FOUND, 503), (HelmFailureReason.INVALID_OBJECT, 400)],
)
async def test_a_failed_install_that_helm_did_not_record_is_not_stored(
    client, database, helm, aii, reason, status_code
):
    await add_chart(database, multi_deployable=False)
    helm.results["install"] = HelmResult(ok=False, message="Error: refused", reason=reason)

    failed = await install(client)

    assert failed.status_code == status_code
    assert "Error: refused" in failed.json()["detail"]
    assert await stored_releases(database) == []
    del helm.results["install"]
    assert (await install(client)).status_code == 201


@pytest.mark.parametrize(
    ("reason", "status_code"),
    [
        (HelmFailureReason.QUOTA_EXCEEDED, 503),
        (HelmFailureReason.UNKNOWN, 503),
        (HelmFailureReason.INVALID_OBJECT, 400),
    ],
)
async def test_a_failed_install_that_helm_recorded_stays_stored(client, database, helm, aii, reason, status_code):
    await add_chart(database, multi_deployable=False)

    async def install_in_part(release, chart, namespace, *, values_file=None, timeout_s=None):
        helm.releases[release, namespace] = HelmReleaseState(status=HelmReleaseStatus.FAILED, revision=1, manifest="")
        return HelmResult(ok=False, message="Error: refused", reason=reason)

    helm.install = install_in_part

    failed = await install(client)

    assert failed.status_code == status_code
    [row] = await stored_releases(database)
    assert str(row.id) in failed.json()["detail"]
    assert "Error: refused" in failed.json()["detail"]
    assert "uninstall" not in [call.method for call in helm.calls]
    assert (await install(client)).status_code == 409


async def test_a_failed_install_stays_stored_when_helm_cannot_read_its_status(client, database, helm, aii):
    await add_chart(database)
    helm.results["install"] = HelmResult(
        ok=False, message="Error: cluster unreachable", reason=HelmFailureReason.CLUSTER_UNREACHABLE
    )
    helm.errors["status"] = HelmError("cluster unreachable")

    response = await install(client)

    assert response.status_code == 503
    [row] = await stored_releases(database)
    assert str(row.id) in response.json()["detail"]


async def test_the_messages_of_helm_do_not_show_the_temporary_folder(client, database, helm, aii):
    await add_chart(database)

    async def dry_run(release, chart, namespace, *, values_file=None, timeout_s=None):
        message = f"Error: see {chart.parent}/chart/templates/a.yaml"
        return HelmResult(ok=False, message=message, reason=HelmFailureReason.UNKNOWN)

    helm.dry_run = dry_run

    response = await install(client)

    assert response.json()["detail"].endswith("Error: see chart/templates/a.yaml")


async def test_an_unknown_project_answers_409(client, database, helm, aii):
    await add_chart(database)
    aii.projects[PROJECT_ID] = None

    response = await install(client)

    assert response.status_code == 409
    assert str(PROJECT_ID) in response.json()["detail"]
    assert helm.calls == []


async def test_an_archived_project_answers_409(client, database, helm, aii):
    await add_chart(database)
    aii.projects[PROJECT_ID] = replace(PROJECT, is_archived=True)

    response = await install(client)

    assert response.status_code == 409
    assert "archived" in response.json()["detail"]
    assert helm.calls == []
    assert await stored_releases(database) == []


async def test_a_dry_run_that_helm_cannot_run_answers_503_and_stores_nothing(client, database, helm, aii):
    await add_chart(database)
    helm.errors["dry_run"] = HelmError("the helm binary is missing")

    response = await install(client)

    assert response.status_code == 503
    assert "the helm binary is missing" in response.json()["detail"]
    assert await stored_releases(database) == []


async def test_an_install_without_an_answer_of_helm_stays_stored(client, database, helm, aii):
    await add_chart(database)
    helm.errors["install"] = HelmError("helm timed out")

    response = await install(client)

    assert response.status_code == 503
    [row] = await stored_releases(database)
    assert str(row.id) in response.json()["detail"]
    assert "helm timed out" in response.json()["detail"]


async def test_an_unreadable_aii_answers_503(client, database, helm, aii):
    await add_chart(database)
    aii.error = AiiError("AII cannot be reached")

    response = await install(client)

    assert response.status_code == 503
    assert response.json() == {"detail": "AII cannot be reached"}
    assert helm.calls == []


async def test_the_parameters_are_checked_before_the_project_is_read(client, database, helm, aii):
    await add_chart(database)

    response = await install(client, project_id=str(uuid4()), parameters={"memory": "8"})

    assert response.status_code == 400


@pytest.mark.parametrize(
    "changes",
    [
        {"name": ""},
        {"name": "a" * 101},
        {"name": "my\nnotebook"},
        {"name": "my\x00notebook"},
        {"name": "my\x85notebook"},
        {"chart_id": "jupyter\x00lab"},
        {"project_id": "not-a-uuid"},
        {"parameters": {"memory": [[8]]}},
        {"parameters": {"memory": {"limit": 8}}},
        {"parameters": {"memory": 1.5}},
        {"unknown_field": 1},
    ],
)
async def test_a_malformed_request_answers_422(client, database, helm, aii, changes):
    await add_chart(database)

    response = await install(client, **changes)

    assert response.status_code == 422
    assert helm.calls == []


async def test_the_log_tells_why_the_platform_could_not_install_a_release(client, database, helm, aii, caplog):
    await add_chart(database)
    helm.errors["install"] = HelmError("helm install did not finish within 330 seconds.")

    response = await install(client)

    assert response.status_code == 503
    assert response.json()["detail"] in caplog.text


async def test_the_log_does_not_repeat_the_values_of_a_refused_request(client, database, helm, aii, caplog):
    await add_chart(database)
    helm.results["dry_run"] = HelmResult(
        ok=False, message="invalid value: my-secret-value", reason=HelmFailureReason.INVALID_VALUES
    )

    response = await install(client)

    assert response.status_code == 400
    assert "my-secret-value" in response.json()["detail"]
    assert "my-secret-value" not in caplog.text


async def add_release(database, name="my-notebook", project_id=PROJECT_ID, installed_at=None, **changes):
    release_id = uuid4()
    release = Release(
        id=release_id,
        chart_id="jupyterlab",
        name=name,
        helm_release_name=f"jupyterlab-{release_id.hex[:8]}",
        namespace=NAMESPACE,
        parameters={},
        installed_at=installed_at or datetime.now(UTC),
        project_id=project_id,
        multi_deployable=True,
        **changes,
    )
    async with database() as db:
        db.add(release)
        await db.commit()
    return release


async def test_no_releases_give_an_empty_list(client):
    response = await client.get("/v1/releases")

    assert response.status_code == 200
    assert response.json() == []


async def test_releases_are_listed_oldest_install_first(client, database):
    await add_chart(database)
    now = datetime.now(UTC)
    newer = await add_release(database, name="newer-notebook", installed_at=now)
    older = await add_release(database, name="older-notebook", installed_at=now - timedelta(hours=1))

    response = await client.get("/v1/releases")

    assert response.status_code == 200
    assert [release["id"] for release in response.json()] == [str(older.id), str(newer.id)]


async def test_releases_are_listed_for_one_project(client, database):
    await add_chart(database)
    other_project_id = uuid4()
    await add_release(database, project_id=PROJECT_ID)
    other = await add_release(database, project_id=other_project_id)

    response = await client.get("/v1/releases", params={"project_id": str(other_project_id)})

    assert response.status_code == 200
    assert [release["id"] for release in response.json()] == [str(other.id)]


async def test_a_project_without_releases_gives_an_empty_list(client, database):
    await add_chart(database)
    await add_release(database)

    response = await client.get("/v1/releases", params={"project_id": str(uuid4())})

    assert response.status_code == 200
    assert response.json() == []


async def test_a_project_id_that_is_no_uuid_answers_422(client):
    response = await client.get("/v1/releases", params={"project_id": "project-a"})

    assert response.status_code == 422


async def test_a_listed_release_holds_what_the_install_answered(client, database, helm, aii):
    await add_chart(database)
    installed = (await install(client, parameters={"dataFolder": "/data", "memory": 16})).json()

    response = await client.get("/v1/releases")

    assert response.json() == [installed]


async def test_a_release_is_read_by_its_id(client, database, helm, aii):
    await add_chart(database)
    installed = (await install(client, parameters={"dataFolder": "/data", "memory": 16})).json()

    response = await client.get(f"/v1/releases/{installed['id']}")

    assert response.status_code == 200
    assert response.json() == installed


async def test_reading_an_unknown_release_answers_404(client):
    release_id = uuid4()

    response = await client.get(f"/v1/releases/{release_id}")

    assert response.status_code == 404
    assert response.json() == {"detail": f"No release with the id '{release_id}' exists."}


async def test_reading_a_release_id_that_is_no_uuid_answers_422(client):
    response = await client.get("/v1/releases/my-notebook")

    assert response.status_code == 422


def set_helm_state(helm, release, status):
    state = HelmReleaseState(status=status, revision=1, manifest="")
    helm.releases[release.helm_release_name, release.namespace] = state


def called_methods(helm):
    return [call.method for call in helm.calls]


LONG_AGO = timedelta(days=1)


async def test_a_release_is_uninstalled(client, database, helm, aii):
    await add_chart(database)
    release = (await install(client)).json()
    other = (await install(client, name="other-notebook")).json()
    helm.calls.clear()

    response = await client.delete(f"/v1/releases/{release['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert [(call.method, call.release, call.namespace) for call in helm.calls] == [
        ("status", release["helm_release_name"], NAMESPACE),
        ("uninstall", release["helm_release_name"], NAMESPACE),
    ]
    assert list(helm.releases) == [(other["helm_release_name"], NAMESPACE)]
    assert [str(row.id) for row in await stored_releases(database)] == [other["id"]]
    assert (await client.get(f"/v1/releases/{release['id']}")).status_code == 404


async def test_a_chart_at_its_limit_can_be_installed_again_after_the_uninstall(client, database, helm, aii):
    await add_chart(database, multi_deployable=False)
    release = (await install(client)).json()
    assert (await install(client)).status_code == 409

    await client.delete(f"/v1/releases/{release['id']}")

    assert (await install(client)).status_code == 201


async def test_uninstalling_an_unknown_release_answers_404(client, helm):
    release_id = uuid4()

    response = await client.delete(f"/v1/releases/{release_id}")

    assert response.status_code == 404
    assert response.json() == {"detail": f"No release with the id '{release_id}' exists."}
    assert helm.calls == []


async def test_uninstalling_a_release_id_that_is_no_uuid_answers_422(client, helm):
    response = await client.delete("/v1/releases/my-notebook")

    assert response.status_code == 422
    assert helm.calls == []


@pytest.mark.parametrize("project", [None, replace(PROJECT, is_archived=True)], ids=["unknown", "archived"])
async def test_a_release_of_a_project_that_is_not_active_is_uninstalled(client, database, helm, aii, project):
    await add_chart(database)
    release = (await install(client)).json()
    aii.projects[PROJECT_ID] = project

    response = await client.delete(f"/v1/releases/{release['id']}")

    assert response.status_code == 204
    assert await stored_releases(database) == []


async def test_a_release_is_uninstalled_when_aii_gives_no_answer(client, database, helm, aii):
    await add_chart(database)
    release = (await install(client)).json()
    aii.error = AiiError("AII is unreachable")

    response = await client.delete(f"/v1/releases/{release['id']}")

    assert response.status_code == 204


@pytest.mark.parametrize(
    "reason",
    [HelmFailureReason.CLUSTER_UNREACHABLE, HelmFailureReason.NO_PERMISSION, HelmFailureReason.UNKNOWN],
)
async def test_a_release_that_helm_does_not_uninstall_stays_stored(client, database, helm, reason, caplog):
    await add_chart(database)
    release = await add_release(database)
    set_helm_state(helm, release, HelmReleaseStatus.DEPLOYED)
    helm.results["uninstall"] = HelmResult(ok=False, message="Error: refused", reason=reason)

    failed = await client.delete(f"/v1/releases/{release.id}")

    assert failed.status_code == 503
    assert str(release.id) in failed.json()["detail"]
    assert "Error: refused" in failed.json()["detail"]
    assert failed.json()["detail"] in caplog.text
    assert [row.id for row in await stored_releases(database)] == [release.id]
    del helm.results["uninstall"]
    assert (await client.delete(f"/v1/releases/{release.id}")).status_code == 204
    assert await stored_releases(database) == []


@pytest.mark.parametrize("method", ["status", "uninstall"])
async def test_a_release_stays_stored_when_helm_gives_no_answer_to_the_uninstall(client, database, helm, method):
    await add_chart(database)
    release = await add_release(database)
    set_helm_state(helm, release, HelmReleaseStatus.DEPLOYED)
    helm.errors[method] = HelmError("helm did not finish in time")

    response = await client.delete(f"/v1/releases/{release.id}")

    assert response.status_code == 503
    assert str(release.id) in response.json()["detail"]
    assert "helm did not finish in time" in response.json()["detail"]
    assert [row.id for row in await stored_releases(database)] == [release.id]


@pytest.mark.parametrize(
    "status", [HelmReleaseStatus.DEPLOYED, HelmReleaseStatus.FAILED, HelmReleaseStatus.UNINSTALLING]
)
async def test_a_release_whose_install_has_ended_is_uninstalled_at_once(client, database, helm, status):
    await add_chart(database)
    release = await add_release(database)
    set_helm_state(helm, release, status)

    response = await client.delete(f"/v1/releases/{release.id}")

    assert response.status_code == 204
    assert helm.releases == {}
    assert await stored_releases(database) == []


@pytest.mark.parametrize("status", [None, HelmReleaseStatus.PENDING_INSTALL])
async def test_a_release_whose_install_can_still_be_running_is_not_uninstalled(client, database, helm, status):
    await add_chart(database)
    release = await add_release(database)
    if status:
        set_helm_state(helm, release, status)

    response = await client.delete(f"/v1/releases/{release.id}")

    assert response.status_code == 409
    assert str(release.id) in response.json()["detail"]
    assert called_methods(helm) == ["status"]
    assert [row.id for row in await stored_releases(database)] == [release.id]


@pytest.mark.parametrize("status", [None, HelmReleaseStatus.PENDING_INSTALL])
async def test_a_release_that_an_interrupted_install_left_behind_is_uninstalled(client, database, helm, status):
    await add_chart(database)
    release = await add_release(database, installed_at=datetime.now(UTC) - LONG_AGO)
    if status:
        set_helm_state(helm, release, status)

    response = await client.delete(f"/v1/releases/{release.id}")

    assert response.status_code == 204
    assert helm.releases == {}
    assert await stored_releases(database) == []


@pytest.mark.parametrize(("age_s", "status_code"), [(145, 409), (155, 204)])
async def test_the_time_limits_of_helm_decide_how_long_an_install_can_run(
    client, database, helm, monkeypatch, age_s, status_code
):
    monkeypatch.setattr(settings, "HELM_CHANGE_TIMEOUT_S", 100)
    monkeypatch.setattr(settings, "HELM_CHECK_TIMEOUT_S", 20)
    monkeypatch.setattr(settings, "HELM_GRACE_S", 10)
    await add_chart(database)
    release = await add_release(database, installed_at=datetime.now(UTC) - timedelta(seconds=age_s))

    response = await client.delete(f"/v1/releases/{release.id}")

    assert response.status_code == status_code


async def test_the_status_of_an_installed_release_is_read(client, database, helm, aii):
    await add_chart(database)
    release = (await install(client)).json()
    helm.calls.clear()

    response = await client.get(f"/v1/releases/{release['id']}/status")

    assert response.status_code == 200
    assert response.json() == {"status": "deployed"}
    assert [(call.method, call.release, call.namespace) for call in helm.calls] == [
        ("status", release["helm_release_name"], NAMESPACE)
    ]


@pytest.mark.parametrize("installed_at", [None, datetime.now(UTC) - LONG_AGO], ids=["now", "long ago"])
@pytest.mark.parametrize("helm_status", [status for status in HelmReleaseStatus if status != "pending-install"])
async def test_every_status_of_helm_has_a_status_of_the_release(client, database, helm, helm_status, installed_at):
    await add_chart(database)
    release = await add_release(database, installed_at=installed_at)
    set_helm_state(helm, release, helm_status)

    response = await client.get(f"/v1/releases/{release.id}/status")

    assert response.status_code == 200
    assert response.json() == {
        "status": {
            "unknown": "unknown",
            "deployed": "deployed",
            "uninstalled": "uninstalling",
            "superseded": "unknown",
            "failed": "failed",
            "uninstalling": "uninstalling",
            "pending-upgrade": "pending",
            "pending-rollback": "pending",
        }[helm_status]
    }


@pytest.mark.parametrize("helm_status", [None, HelmReleaseStatus.PENDING_INSTALL])
async def test_a_release_is_pending_as_long_as_its_install_blocks_the_uninstall(client, database, helm, helm_status):
    await add_chart(database)
    release = await add_release(database)
    if helm_status:
        set_helm_state(helm, release, helm_status)

    response = await client.get(f"/v1/releases/{release.id}/status")

    assert response.json() == {"status": "pending"}
    assert (await client.delete(f"/v1/releases/{release.id}")).status_code == 409


@pytest.mark.parametrize(("helm_status", "status"), [(None, "missing"), (HelmReleaseStatus.PENDING_INSTALL, "failed")])
async def test_a_release_with_an_interrupted_install_is_not_pending(client, database, helm, helm_status, status):
    await add_chart(database)
    release = await add_release(database, installed_at=datetime.now(UTC) - LONG_AGO)
    if helm_status:
        set_helm_state(helm, release, helm_status)

    response = await client.get(f"/v1/releases/{release.id}/status")

    assert response.json() == {"status": status}
    assert (await client.delete(f"/v1/releases/{release.id}")).status_code == 204


async def test_the_status_of_an_unknown_release_answers_404(client, helm):
    release_id = uuid4()

    response = await client.get(f"/v1/releases/{release_id}/status")

    assert response.status_code == 404
    assert response.json() == {"detail": f"No release with the id '{release_id}' exists."}
    assert helm.calls == []


async def test_the_status_of_a_release_id_that_is_no_uuid_answers_422(client, helm):
    response = await client.get("/v1/releases/my-notebook/status")

    assert response.status_code == 422
    assert helm.calls == []


async def test_the_status_answers_503_when_helm_gives_no_answer(client, database, helm):
    await add_chart(database)
    release = await add_release(database)
    set_helm_state(helm, release, HelmReleaseStatus.DEPLOYED)
    helm.errors["status"] = HelmError("Error: Kubernetes cluster unreachable")

    response = await client.get(f"/v1/releases/{release.id}/status")

    assert response.status_code == 503
    assert response.json() == {"detail": "Error: Kubernetes cluster unreachable"}
    assert [row.id for row in await stored_releases(database)] == [release.id]
