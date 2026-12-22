import gzip
import io
import json
import shutil
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from app import crud
from app.config import settings
from app.helm import HelmError, HelmResult
from app.models import Chart, Release
from app.schemas import HelmChartContent
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from tests.helpers import EXAMPLE_DIR, pack_folder, register

pytestmark = pytest.mark.asyncio


def linted_files(helm):
    return [call.chart_files for call in helm.calls if call.method == "lint"]


@pytest.fixture
def example_dir(tmp_path):
    return Path(shutil.copytree(EXAMPLE_DIR, tmp_path / "helm-chart-content"))


def pack_entries(*entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for entry, file_bytes in entries:
            tar.addfile(entry, io.BytesIO(file_bytes) if file_bytes is not None else None)
    return buffer.getvalue()


def file_entry(name, file_bytes=b""):
    entry = tarfile.TarInfo(name)
    entry.size = len(file_bytes)
    return entry, file_bytes


async def load_chart(database, chart_id="jupyterlab"):
    async with database() as db:
        return await db.get(Chart, chart_id, options=[undefer(Chart.chart_archive)])


async def test_a_chart_is_registered(client, database, helm):
    chart_bytes = pack_folder()

    response = await register(client, chart_bytes)

    assert response.status_code == 201
    written_content = json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text())
    full_content = HelmChartContent.model_validate(written_content).model_dump(mode="json")
    assert response.json() == {"id": "jupyterlab", "version": "4.3.0", "content": full_content}
    chart = await load_chart(database)
    assert chart.name == "jupyterlab"
    assert chart.version == "4.3.0"
    assert chart.content == written_content
    assert chart.chart_archive == chart_bytes


async def test_helm_lint_checks_the_unpacked_chart(client, helm):
    await register(client, pack_folder())

    assert linted_files(helm) == [["Chart.yaml", "templates", "templates/configmap.yaml", "values.yaml"]]


async def test_helm_lint_gets_the_defaults_and_the_values_that_an_install_passes(client, helm):
    await register(client, pack_folder())

    [call] = helm.calls
    assert call.values["data"] == {"projectFolder": "/"}
    assert call.values["resources"] == {"limits": {"memory": 8}}
    platform_values = call.values["global"]["kaapana"]
    assert platform_values["registry_url"] == "registry.example"
    assert platform_values["project"]["namespace"] == "site-a-project-00000000"
    assert call.values["global"]["registry_url"] == "registry.example"
    assert call.values["global"]["project_namespace"] == "site-a-project-00000000"


async def test_the_caller_chooses_the_id(client, database, helm):
    response = await register(client, pack_folder(), chart_id="jupyterlab-4.3.0")

    assert response.status_code == 201
    assert response.json()["id"] == "jupyterlab-4.3.0"
    assert (await load_chart(database, "jupyterlab-4.3.0")).content["name"] == "jupyterlab"


async def test_a_taken_id_answers_409_and_keeps_the_stored_chart(client, database, helm, example_dir):
    first_chart_bytes = pack_folder()
    await register(client, first_chart_bytes)
    (example_dir / "chart/values.yaml").write_text(
        "data:\n  projectFolder: /other\nresources:\n  limits:\n    memory: 4\n"
    )

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 409
    assert response.json() == {"detail": "A chart with the id 'jupyterlab' is already registered."}
    assert (await load_chart(database)).chart_archive == first_chart_bytes


async def test_another_database_error_is_not_answered_as_a_taken_id(client, database, helm, monkeypatch):
    async def fail_with_integrity_error(db, chart):
        raise IntegrityError("INSERT INTO charts", {}, Exception("not null violation"))

    monkeypatch.setattr(crud, "create_chart", fail_with_integrity_error)

    with pytest.raises(IntegrityError):
        await register(client, pack_folder())

    assert await load_chart(database) is None


async def test_repeating_the_same_registration_answers_409(client, helm):
    await register(client, pack_folder())

    response = await register(client, pack_folder())

    assert response.status_code == 409


@pytest.mark.parametrize("chart_id", ["", "Jupyterlab", "-jupyterlab", "jupyter/lab", "a" * 254])
async def test_an_invalid_id_answers_422(client, helm, chart_id):
    response = await register(client, pack_folder(), chart_id=chart_id)

    assert response.status_code == 422


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize("chart_id", ["Jupyterlab", "jupyter%00lab"])
async def test_an_invalid_id_in_the_path_answers_422(client, method, chart_id):
    response = await client.request(method, f"/v1/charts/{chart_id}")

    assert response.status_code == 422


async def test_a_file_that_is_no_tar_gz_answers_400(client, database, helm):
    response = await register(client, b"not a tar.gz file")

    assert response.status_code == 400
    assert response.json()["detail"].startswith("The file is not a readable tar.gz file")
    assert await load_chart(database) is None


async def test_a_file_larger_than_the_limit_answers_400(client, helm, monkeypatch):
    monkeypatch.setattr(settings, "MAX_CHART_FILE_BYTES", 1024 * 1024)

    response = await register(client, b"\0" * (1024 * 1024 + 1))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file is larger than 1 MiB."}


async def test_a_file_that_unpacks_larger_than_the_limit_answers_400(client, helm, monkeypatch):
    monkeypatch.setattr(settings, "MAX_UNPACKED_CHART_BYTES", 2 * 1024 * 1024)

    response = await register(client, pack_entries(file_entry("big", b"\0" * 2 * 1024 * 1024)))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file unpacks to more than 2 MiB."}


async def test_a_file_with_too_many_entries_answers_400(client, helm, monkeypatch):
    monkeypatch.setattr(settings, "MAX_CHART_FILE_ENTRIES", 3)

    response = await register(client, pack_entries(*(file_entry(f"file-{number}") for number in range(4))))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds more than 3 entries."}


async def test_a_gzip_file_that_holds_no_tar_answers_400(client, helm):
    response = await register(client, gzip.compress(b"no tar"))

    assert response.status_code == 400
    assert response.json()["detail"].startswith("The file is not a readable tar.gz file:")


async def test_a_file_with_a_link_answers_400(client, helm):
    link = tarfile.TarInfo("chart")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc"

    response = await register(client, pack_entries((link, None)))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds the link 'chart', and links are not allowed."}


async def test_a_file_with_a_special_file_answers_400(client, helm):
    pipe = tarfile.TarInfo("chart")
    pipe.type = tarfile.FIFOTYPE

    response = await register(client, pack_entries((pipe, None)))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds 'chart', which is neither a file nor a folder."}


async def test_a_file_with_a_path_that_leads_out_of_it_answers_400(client, helm):
    response = await register(client, pack_entries(file_entry("../escape", b"x")))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds the path '../escape', which leads out of it."}


async def test_a_file_without_the_content_file_answers_400(client, helm, example_dir):
    (example_dir / "helm-chart-content.json").unlink()

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds no 'helm-chart-content.json' at its root."}


async def test_a_file_without_the_chart_folder_answers_400(client, helm, example_dir):
    shutil.rmtree(example_dir / "chart")

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json() == {"detail": "The file holds no folder 'chart' at its root."}


async def test_a_file_with_other_entries_at_its_root_answers_400(client, helm, example_dir):
    (example_dir / "README.md").write_text("readme")
    (example_dir / "LICENSE").write_text("license")

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json() == {
        "detail": "Only 'helm-chart-content.json' and 'chart' are allowed at the root of the file, "
        "but it also holds: LICENSE, README.md."
    }


async def test_a_content_file_that_does_not_fit_its_schema_answers_400(client, helm, example_dir):
    content_file = example_dir / "helm-chart-content.json"
    chart_content = json.loads(content_file.read_text())
    chart_content["name"] = "Jupyter Lab"
    del chart_content["display_name"]
    content_file.write_text(json.dumps(chart_content))

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("'helm-chart-content.json' is not valid:")
    assert "\n- name: " in detail
    assert "\n- display_name: Field required" in detail


async def test_a_content_file_that_is_no_json_answers_400(client, helm, example_dir):
    (example_dir / "helm-chart-content.json").write_text("{unclosed")

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json()["detail"].startswith("'helm-chart-content.json' is not valid:\n- Invalid JSON")


async def test_a_parameter_that_points_nowhere_answers_400(client, helm, example_dir):
    (example_dir / "chart/values.yaml").write_text("data:\n  projectFolder: /\n")

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json() == {
        "detail": "The parameter 'memory' sets the chart value 'resources.limits.memory', "
        "which does not exist in the values.yaml of the chart."
    }
    assert helm.calls == []


async def test_all_problems_of_the_parameters_are_in_the_answer(client, database, helm, example_dir):
    content_file = example_dir / "helm-chart-content.json"
    chart_content = json.loads(content_file.read_text())
    chart_content["parameters"][0]["chart_value"] = "global.kaapana.release.name"
    chart_content["parameters"][1]["default"] = 65
    content_file.write_text(json.dumps(chart_content))

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert "global.kaapana.release.name" in response.json()["detail"]
    assert "The default of the parameter 'memory'" in response.json()["detail"]
    assert await load_chart(database) is None


async def test_a_parameter_of_a_chart_without_values_file_answers_400(client, helm, example_dir):
    (example_dir / "chart/values.yaml").unlink()

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert "which does not exist in the values.yaml of the chart" in response.json()["detail"]


@pytest.mark.parametrize(
    "values",
    ["data: [unclosed", "day: 2024-13-45", "number: !!int ''", "flag: !!bool x", "time: !!timestamp x"],
)
async def test_a_values_file_that_is_no_yaml_answers_400(client, helm, example_dir, values):
    (example_dir / "chart/values.yaml").write_text(values)

    response = await register(client, pack_folder(example_dir))

    assert response.status_code == 400
    assert response.json()["detail"].startswith("The values.yaml of the chart is not valid YAML")


async def test_a_chart_that_helm_lint_rejects_answers_400(client, database, helm):
    helm.results["lint"] = HelmResult(ok=False, message="[ERROR] Chart.yaml: version is required")

    response = await register(client, pack_folder())

    assert response.status_code == 400
    assert response.json() == {"detail": "helm lint rejects the chart:\n[ERROR] Chart.yaml: version is required"}
    assert await load_chart(database) is None


async def test_a_chart_that_helm_cannot_check_answers_503(client, database, helm):
    helm.errors["lint"] = HelmError("helm lint did not finish within 60 seconds.")

    response = await register(client, pack_folder())

    assert response.status_code == 503
    assert response.json() == {"detail": "helm lint did not finish within 60 seconds."}
    assert await load_chart(database) is None


async def test_a_chart_is_unregistered(client, database, helm):
    await register(client, pack_folder())

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 204
    assert await load_chart(database) is None


async def test_unregistering_an_unknown_chart_answers_404(client):
    response = await client.delete("/v1/charts/unknown")

    assert response.status_code == 404
    assert response.json() == {"detail": "No chart with the id 'unknown' is registered."}


async def test_a_chart_with_releases_is_not_unregistered(client, database, helm):
    await register(client, pack_folder())
    async with database() as db:
        db.add(
            Release(
                id=uuid4(),
                chart_id="jupyterlab",
                name="My notebook",
                helm_release_name="jupyterlab-1",
                namespace="project-a",
                parameters={},
                installed_at=datetime.now(UTC),
                project_id=uuid4(),
                multi_deployable=True,
            )
        )
        await db.commit()

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Releases of the chart 'jupyterlab' exist. Uninstall them before you unregister it."
    }
    assert await load_chart(database) is not None


async def test_an_unregistered_id_can_be_registered_again(client, helm):
    await register(client, pack_folder())
    await client.delete("/v1/charts/jupyterlab")

    response = await register(client, pack_folder())

    assert response.status_code == 201


async def test_no_registered_charts_give_an_empty_list(client):
    response = await client.get("/v1/charts")

    assert response.status_code == 200
    assert response.json() == []


async def test_all_registered_charts_are_listed_by_id(client, helm):
    await register(client, pack_folder(), chart_id="jupyterlab-b")
    await register(client, pack_folder(), chart_id="jupyterlab-a")

    response = await client.get("/v1/charts")

    assert response.status_code == 200
    assert [chart["id"] for chart in response.json()] == ["jupyterlab-a", "jupyterlab-b"]


async def test_a_listed_chart_holds_its_content_but_not_its_file(client, helm):
    registered = (await register(client, pack_folder())).json()

    response = await client.get("/v1/charts")

    assert response.json() == [registered]
    assert set(registered) == {"id", "version", "content"}


async def test_a_chart_is_read_by_its_id(client, helm):
    registered = (await register(client, pack_folder())).json()

    response = await client.get("/v1/charts/jupyterlab")

    assert response.status_code == 200
    assert response.json() == registered


async def test_reading_an_unknown_chart_answers_404(client):
    response = await client.get("/v1/charts/unknown")

    assert response.status_code == 404
    assert response.json() == {"detail": "No chart with the id 'unknown' is registered."}


async def test_an_unregistered_chart_is_no_longer_listed(client, helm):
    await register(client, pack_folder())
    await client.delete("/v1/charts/jupyterlab")

    assert (await client.get("/v1/charts")).json() == []
    assert (await client.get("/v1/charts/jupyterlab")).status_code == 404
