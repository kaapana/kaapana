import copy
import gzip
import io
import json
import shutil
import tarfile
import tempfile

import pytest
from app import examples
from app.models import ApplicationVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import CHART, archive, put, register, registration

PROJECT_1 = "0b1e8f0a-5c1d-4f6e-9a57-3d2c8e4b7a11"
PROJECT_2 = "7f3a2c94-1e0b-4d8a-b6c5-9e2f1a0d4c33"

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fake_helm")]


def _entry(name, data=b"", **attributes):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for attribute, value in attributes.items():
        setattr(info, attribute, value)
    return info, data


def _problems(response):
    assert response.status_code == 400
    return response.json()["detail"]


async def _stored_archive(database, application_id, version):
    async with database() as db:
        return await db.scalar(
            select(ApplicationVersion.chart_archive).where(
                ApplicationVersion.application_id == application_id, ApplicationVersion.version == version
            )
        )


async def _json(client, path, **params):
    return (await client.get(path, params=params)).json()


@pytest.fixture
def changed_chart(tmp_path):
    return shutil.copytree(CHART, tmp_path / "changed-chart")


@pytest.fixture
def temporary_files(tmp_path, monkeypatch):
    folder = tmp_path / "temporary-files"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


async def test_a_new_version_answers_201_with_its_location(client):
    response = await register(client)

    assert response.status_code == 201
    assert response.headers["Location"] == "/applications/jupyterlab/versions/4.3.0"
    assert response.json()["content"]["display_name"] == "JupyterLab"
    assert response.json()["deregistered_at"] is None


async def test_the_archive_is_stored_as_it_was_sent(client, database):
    body = registration()

    await put(client, body)

    assert await _stored_archive(database, "jupyterlab", "4.3.0") == body


async def test_the_archive_is_not_part_of_any_answer(client):
    registered = await register(client)

    for answer in (
        registered.json(),
        await _json(client, "/v1/applications/jupyterlab/versions/4.3.0"),
        (await _json(client, "/v1/applications/jupyterlab/versions"))[0],
    ):
        assert set(answer) == {"application_id", "version", "registered_at", "deregistered_at", "content"}
    assert (await client.get("/v1/applications/jupyterlab")).status_code == 200
    assert (await client.get("/v1/applications")).status_code == 200


async def test_the_same_content_again_answers_200_and_changes_nothing(client):
    first = await register(client)

    second = await register(client)

    assert second.status_code == 200
    assert second.headers["Location"] == first.headers["Location"]
    assert second.json()["content"] == first.json()["content"]
    # SQLite drops the time zone, so only the time itself is compared.
    assert second.json()["registered_at"][:26] == first.json()["registered_at"][:26]


async def test_the_same_content_packed_again_answers_200(client, database):
    first = archive(mtime=0)
    second = archive(mtime=1)
    assert first != second

    assert (await put(client, first)).status_code == 201
    assert (await put(client, second)).status_code == 200
    assert await _stored_archive(database, "jupyterlab", "4.3.0") == first


async def test_the_same_content_formatted_differently_answers_409(client):
    await register(client)
    reformatted = json.dumps(examples.HELM_CHART_CONTENT, indent=4).encode()

    assert (await put(client, archive(reformatted))).status_code == 409


async def test_another_content_under_the_same_version_answers_409(client):
    await register(client)

    response = await register(client, description="A changed description.")

    assert response.status_code == 409
    stored = await _json(client, "/v1/applications/jupyterlab/versions/4.3.0")
    assert stored["content"]["description"] != "A changed description."


async def test_a_changed_chart_under_the_same_version_answers_409(client, changed_chart):
    await register(client)
    template = changed_chart / "templates/configmap.yaml"
    template.write_text(template.read_text() + "  added: value\n")

    assert (await register(client, chart=changed_chart)).status_code == 409


async def test_a_body_over_2_mib_answers_413(client):
    response = await put(client, bytes(2 * 1024 * 1024 + 1))

    assert response.status_code == 413
    assert isinstance(response.json()["detail"], str)


@pytest.mark.parametrize("content_type", ["application/json", "application/x-tar", ""])
async def test_a_body_that_is_not_a_gzip_archive_by_its_type_answers_415(client, content_type):
    response = await put(client, registration(), content_type=content_type)

    assert response.status_code == 415
    assert isinstance(response.json()["detail"], str)


async def test_the_media_type_may_carry_parameters(client):
    response = await put(client, registration(), content_type="Application/Gzip; charset=binary")

    assert response.status_code == 201


@pytest.mark.parametrize(
    "body",
    [b"", b"not an archive", gzip.compress(b"not a tar file"), registration()[:-100]],
    ids=["empty", "not gzip", "gzip without a tar", "cut off"],
)
async def test_a_body_that_is_no_tar_gz_archive_answers_400(client, body):
    assert "not a readable tar.gz archive" in _problems(await put(client, body))


@pytest.mark.parametrize(
    "link",
    [
        _entry("chart/templates/link.yaml", type=tarfile.SYMTYPE, linkname="/etc/passwd"),
        _entry("chart/templates/link.yaml", type=tarfile.LNKTYPE, linkname="chart/values.yaml"),
    ],
    ids=["symbolic", "hard"],
)
async def test_an_archive_with_a_link_answers_400(client, link):
    assert "chart/templates/link.yaml" in _problems(await put(client, archive(entries=[link])))


async def test_an_archive_with_a_device_answers_400(client):
    device = _entry("chart/templates/null", type=tarfile.CHRTYPE, devmajor=1, devminor=3)

    assert "chart/templates/null" in _problems(await put(client, archive(entries=[device])))


@pytest.mark.parametrize("name", ["../outside.yaml", "chart/../../outside.yaml"])
async def test_an_archive_with_a_path_that_leaves_it_answers_400(client, name, temporary_files):
    assert name in _problems(await put(client, archive(entries=[_entry(name, b"x")])))
    assert not (temporary_files / "outside.yaml").exists()


async def test_an_archive_whose_paths_collide_answers_400(client):
    collision = [_entry("chart", b"a file"), _entry("chart/values.yaml", b"data: {}\n")]

    assert "chart/values.yaml" in _problems(await put(client, archive(chart=None, entries=collision)))


async def test_an_archive_with_more_than_2000_entries_answers_400(client):
    files = [_entry(f"chart/files/{number}.txt") for number in range(2000)]

    assert "more than 2000 entries" in _problems(await put(client, archive(entries=files)))


async def test_an_archive_that_unpacks_to_more_than_32_mib_answers_400(client):
    big = _entry("chart/files/big.bin", bytes(32 * 1024 * 1024 + 1))

    assert "more than 32 MiB" in _problems(await put(client, archive(entries=[big])))


async def test_a_header_that_unpacks_to_more_than_32_mib_answers_400(client):
    info, data = _entry("chart/files/empty.txt")
    info.pax_headers = {"comment": "x" * 32 * 1024 * 1024}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(info, io.BytesIO(data))

    assert "more than 32 MiB" in _problems(await put(client, buffer.getvalue()))


async def test_a_sparse_file_counts_with_its_full_size(client):
    # tarfile cannot write a sparse file, so the header is written by hand. It is 512 bytes and
    # unpacks to a file of 1 TiB.
    header = bytearray(tarfile.TarInfo("chart/files/sparse.bin").tobuf(tarfile.GNU_FORMAT))
    header[156:157] = tarfile.GNUTYPE_SPARSE
    header[483:495] = tarfile.itn(2**40, 12, tarfile.GNU_FORMAT)
    header[148:156] = b" " * 8
    header[148:156] = b"%06o\0 " % sum(header)

    assert "more than 32 MiB" in _problems(await put(client, gzip.compress(bytes(header) + bytes(1024))))


@pytest.mark.parametrize(
    ("body", "missing"),
    [(archive(content=None), "helm-chart-content.json"), (archive(chart=None), "chart")],
    ids=["content", "chart"],
)
async def test_an_archive_without_content_or_chart_answers_400(client, body, missing):
    assert f"'{missing}'" in _problems(await put(client, body))


async def test_an_archive_with_another_entry_at_its_root_answers_400(client):
    assert "notes.txt" in _problems(await put(client, archive(entries=[_entry("notes.txt", b"x")])))


async def test_a_content_that_is_no_json_answers_400(client):
    assert "helm-chart-content.json" in _problems(await put(client, archive(content=b"{")))


async def test_a_content_that_does_not_fit_the_schema_names_every_field(client):
    content = copy.deepcopy(examples.HELM_CHART_CONTENT)
    del content["display_name"]
    content["multi_deployable"] = "sometimes"

    detail = _problems(await put(client, archive(content)))

    assert "display_name" in detail
    assert "multi_deployable" in detail


async def test_a_content_with_an_unknown_field_answers_400(client):
    assert "unknown" in _problems(await register(client, unknown=1))


async def test_an_invalid_chart_answers_400_with_every_problem(client, changed_chart):
    (changed_chart / "Chart.yaml").write_text("apiVersion: v2\nname: jupyterlab\n")
    (changed_chart / "values.yaml").write_text(
        (changed_chart / "values.yaml").read_text() + "global:\n  kaapana:\n    hostname: x\n"
    )
    parameters = examples.HELM_CHART_CONTENT["parameters"] + [
        {"key": "cpus", "label": "CPUs", "type": "integer", "chart_value": "resources.limits.cpu"},
        {"key": "host", "label": "Host", "type": "string", "chart_value": "global.kaapana.hostname"},
    ]

    detail = _problems(await register(client, chart=changed_chart, parameters=parameters))

    assert "version is required" in detail
    assert "'resources.limits.cpu'" in detail
    assert "'global.kaapana.hostname'" in detail
    assert "'data.projectFolder'" not in detail
    assert await _json(client, "/v1/applications") == []


@pytest.mark.parametrize("chart_value", ["global", "global.kaapana", "global.kaapana.hostname"])
async def test_a_parameter_cannot_set_the_platform_values_or_a_parent_of_them(client, changed_chart, chart_value):
    values = changed_chart / "values.yaml"
    values.write_text(values.read_text() + "global:\n  kaapana:\n    hostname: x\n")
    parameters = [{"key": "host", "label": "Host", "type": "string", "chart_value": chart_value}]

    assert "set by Kaapana" in _problems(await register(client, chart=changed_chart, parameters=parameters))


async def test_a_parameter_can_set_another_value_below_global(client, changed_chart):
    values = changed_chart / "values.yaml"
    values.write_text(values.read_text() + "global:\n  kaapanax: x\n")
    parameters = [{"key": "x", "label": "X", "type": "string", "chart_value": "global.kaapanax"}]

    assert (await register(client, chart=changed_chart, parameters=parameters)).status_code == 201


@pytest.mark.parametrize("values", [b"data: [", b"data:\n  projectFolder: \xff\xfe\n"], ids=["not YAML", "not UTF-8"])
async def test_a_values_file_that_cannot_be_read_answers_400(client, changed_chart, values):
    (changed_chart / "values.yaml").write_bytes(values)

    assert "values.yaml of the chart is not valid YAML" in _problems(await register(client, chart=changed_chart))


@pytest.mark.parametrize(
    "name", ["JupyterLab", "1lab", "jupyter--lab", "jupyterlab-", "jupyter_lab", "a" * 45], ids=str
)
async def test_an_invalid_application_id_answers_400(client, name):
    assert "name" in _problems(await register(client, name=name))


async def test_an_application_id_of_44_characters_is_accepted(client):
    assert (await register(client, name="a" * 44)).status_code == 201


async def test_the_temporary_files_are_removed_after_a_registration(client, temporary_files):
    assert (await register(client)).status_code == 201

    assert list(temporary_files.iterdir()) == []


async def test_the_temporary_files_are_removed_after_a_failed_registration(client, changed_chart, temporary_files):
    (changed_chart / "Chart.yaml").write_text("apiVersion: v2\nname: jupyterlab\n")

    assert (await register(client, chart=changed_chart)).status_code == 400

    assert list(temporary_files.iterdir()) == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/applications/other/versions/4.3.0", registration()),
        ("/v1/applications/jupyterlab/versions/4.3.1", registration()),
        ("/v1/applications/jupyterlab/versions/latest", registration(version="latest")),
    ],
    ids=["id differs from the name", "version differs from the content", "not a semantic version"],
)
async def test_an_invalid_registration_answers_400_and_stores_nothing(client, path, body):
    response = await put(client, body, path)

    assert response.status_code == 400
    assert isinstance(response.json()["detail"], str)
    assert await _json(client, "/v1/applications") == []


async def test_a_boolean_parameter_without_a_default_is_stored_without_one(client):
    parameters = [{"key": "sync", "label": "Sync", "type": "boolean", "chart_value": "data.projectFolder"}]

    stored = (await register(client, parameters=parameters)).json()

    assert stored["content"]["parameters"][0]["default"] is None


async def test_an_application_shows_its_versions_newest_first(client):
    for version in ("4.2.5", "4.10.0", "4.3.0", "4.10.0-rc.1"):
        await register(client, version)

    application = await _json(client, "/v1/applications/jupyterlab")

    assert application["versions"] == ["4.10.0", "4.10.0-rc.1", "4.3.0", "4.2.5"]
    assert application["latest_version"] == "4.10.0"
    versions = await _json(client, "/v1/applications/jupyterlab/versions")
    assert [version["version"] for version in versions] == application["versions"]


async def test_an_application_takes_its_name_from_its_newest_version(client):
    await register(client, "4.3.0", display_name="Old name")
    await register(client, "5.0.0", display_name="New name")

    assert (await _json(client, "/v1/applications/jupyterlab"))["display_name"] == "New name"


async def test_applications_are_listed_once_each(client):
    await register(client, "4.2.5")
    await register(client, "4.3.0")
    await register(client, "1.0.0", name="mitk-workbench")

    applications = await _json(client, "/v1/applications")

    assert [application["id"] for application in applications] == ["jupyterlab", "mitk-workbench"]


@pytest.mark.parametrize(
    "path",
    ["/v1/applications/unknown", "/v1/applications/unknown/versions", "/v1/applications/jupyterlab/versions/9.9.9"],
)
async def test_an_unknown_application_or_version_answers_404(client, path):
    await register(client)

    assert (await client.get(path)).status_code == 404


async def test_a_deregistered_version_is_gone_and_the_others_stay(client):
    await register(client, "4.2.5")
    await register(client, "4.3.0")

    response = await client.delete("/v1/applications/jupyterlab/versions/4.3.0")

    assert response.status_code == 204
    assert (await client.get("/v1/applications/jupyterlab/versions/4.3.0")).status_code == 404
    assert (await _json(client, "/v1/applications/jupyterlab"))["versions"] == ["4.2.5"]


async def test_deregistering_the_last_version_removes_the_application(client):
    await register(client)

    await client.delete("/v1/applications/jupyterlab/versions/4.3.0")

    assert await _json(client, "/v1/applications") == []
    assert (await client.get("/v1/applications/jupyterlab")).status_code == 404


async def test_a_version_deregistered_while_it_is_registered_answers_409(client, monkeypatch):
    await register(client)
    original_get = AsyncSession.get

    # After its insert fails, the registration reads the stored version with `get`.
    async def _get_after_a_deregistration(db, *args, **kwargs):
        monkeypatch.setattr(AsyncSession, "get", original_get)
        assert (await client.delete("/v1/applications/jupyterlab/versions/4.3.0")).status_code == 204
        return await original_get(db, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", _get_after_a_deregistration)

    response = await register(client)

    assert response.status_code == 409
    assert "was deregistered while it was registered" in response.json()["detail"]


async def test_deregistering_can_be_repeated(client):
    assert (await client.delete("/v1/applications/jupyterlab/versions/4.3.0")).status_code == 204


async def test_a_deregistered_version_can_be_registered_again_with_another_content(client):
    await register(client)
    await client.delete("/v1/applications/jupyterlab/versions/4.3.0")

    assert (await register(client, description="A changed description.")).status_code == 201


async def test_a_new_application_is_enabled_in_no_project(client):
    await register(client)

    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == []
    assert await _json(client, "/v1/applications", project_id=PROJECT_1) == []


async def test_enabling_lists_the_application_in_that_project_only(client):
    await register(client)
    await register(client, "1.0.0", name="mitk-workbench")

    response = await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")

    assert response.status_code == 204
    enabled = await _json(client, "/v1/applications", project_id=PROJECT_1)
    assert [application["id"] for application in enabled] == ["jupyterlab"]
    assert await _json(client, "/v1/applications", project_id=PROJECT_2) == []
    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == [PROJECT_1]


async def test_a_project_id_that_is_no_uuid_is_refused(client):
    await register(client)

    assert (await client.put("/v1/projects/lung-ct/enabled-applications/jupyterlab")).status_code == 422
    assert (await client.delete("/v1/projects/lung-ct/enabled-applications/jupyterlab")).status_code == 422
    assert (await client.get("/v1/applications", params={"project_id": "lung-ct"})).status_code == 422


async def test_a_project_id_means_the_same_project_in_upper_and_lower_case(client):
    await register(client)

    await client.put(f"/v1/projects/{PROJECT_1.upper()}/enabled-applications/jupyterlab")

    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == [PROJECT_1]
    assert len(await _json(client, "/v1/applications", project_id=PROJECT_1)) == 1


async def test_enabling_twice_changes_nothing(client):
    await register(client)
    await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")

    assert (await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")).status_code == 204
    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == [PROJECT_1]


async def test_disabling_removes_the_application_from_the_project(client):
    await register(client)
    await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")
    await client.put(f"/v1/projects/{PROJECT_2}/enabled-applications/jupyterlab")

    response = await client.delete(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")

    assert response.status_code == 204
    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == [PROJECT_2]


async def test_disabling_an_application_that_is_not_enabled_changes_nothing(client):
    await register(client)

    assert (await client.delete(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")).status_code == 204


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_enablement_of_an_unknown_application_answers_404(client, method):
    response = await client.request(method, f"/v1/projects/{PROJECT_1}/enabled-applications/unknown")

    assert response.status_code == 404


async def test_an_enablement_covers_a_version_that_is_registered_later(client):
    await register(client, "4.2.5")
    await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")

    await register(client, "4.3.0")

    listed = await _json(client, "/v1/applications", project_id=PROJECT_1)
    assert listed[0]["versions"] == ["4.3.0", "4.2.5"]


async def test_an_application_that_is_registered_again_starts_disabled(client):
    await register(client)
    await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")
    await client.delete("/v1/applications/jupyterlab/versions/4.3.0")

    await register(client)

    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == []


async def test_an_enablement_that_outlived_its_application_does_not_enable_the_next_one(client):
    await register(client, "4.2.5")
    await register(client, "4.3.0")
    await client.put(f"/v1/projects/{PROJECT_1}/enabled-applications/jupyterlab")
    await client.delete("/v1/applications/jupyterlab/versions/4.2.5")
    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == [PROJECT_1]
    await client.delete("/v1/applications/jupyterlab/versions/4.3.0")

    await register(client, "5.0.0")

    assert (await _json(client, "/v1/applications/jupyterlab"))["enabled_project_ids"] == []
