import asyncio
import gzip
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app import crud
from app.config import settings
from app.dependencies import get_db
from app.main import app
from app.models import Base, Chart, Release
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, delete, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import undefer

from tests.fake_aii import NAMESPACE
from tests.helpers import EXAMPLE_DIR, pack_folder, register

DATABASE_URL = os.environ.get("HELM_API_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(DATABASE_URL is None, reason="HELM_API_TEST_DATABASE_URL is not set."),
]


@pytest_asyncio.fixture
async def schema(monkeypatch):
    """Create an empty schema for the test.

    Every connection uses it as its only search path, so the test cannot change other data in the database.
    """
    name = f"helm_api_test_{uuid4().hex}"
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{name}"'))

    def _connect_in_schema(dialect, connection_record, cargs, cparams):
        cparams["server_settings"] = {"search_path": name}

    # The listener sits on the class, so that it also covers the engine that alembic creates.
    event.listen(Engine, "do_connect", _connect_in_schema)
    monkeypatch.setattr(settings, "DATABASE_URL", DATABASE_URL)
    yield name
    event.remove(Engine, "do_connect", _connect_in_schema)
    async with admin.begin() as connection:
        await connection.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
    await admin.dispose()


@pytest_asyncio.fixture
async def database(schema, alembic_config):
    await asyncio.to_thread(command.upgrade, alembic_config, "head")
    engine = create_async_engine(DATABASE_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _chart(chart_id="jupyterlab"):
    return Chart(id=chart_id, name="jupyterlab", version="4.3.0", content={}, chart_archive=b"archive")


def _release(chart_id="jupyterlab", helm_release_name="jupyterlab-1"):
    return Release(
        id=uuid4(),
        chart_id=chart_id,
        name="My notebook",
        helm_release_name=helm_release_name,
        namespace="project-a",
        parameters={},
        installed_at=datetime.now(UTC),
        project_id=uuid4(),
        multi_deployable=True,
    )


async def _store(database, *rows):
    async with database() as db:
        db.add_all(rows)
        await db.commit()


async def test_the_migration_creates_exactly_the_schema_of_the_models(schema, alembic_config):
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    engine = create_async_engine(DATABASE_URL)
    async with engine.connect() as connection:
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
        columns = await connection.execute(
            text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema()"
            )
        )
        column_types = {f"{table}.{column}": data_type for table, column, data_type in columns}
    await engine.dispose()

    assert differences == []
    assert column_types["charts.chart_archive"] == "bytea"
    assert column_types["releases.id"] == "uuid"
    assert column_types["releases.project_id"] == "uuid"


async def test_a_chart_and_its_release_are_stored(database):
    release = _release()

    await _store(database, _chart())
    await _store(database, release)

    async with database() as db:
        stored = await db.get(Release, release.id)
    assert stored.chart_id == "jupyterlab"


async def test_a_release_needs_a_registered_chart(database):
    with pytest.raises(IntegrityError):
        await _store(database, _release(chart_id="unknown"))


async def test_a_chart_cannot_be_deleted_while_a_release_of_it_exists(database):
    await _store(database, _chart())
    await _store(database, _release())

    with pytest.raises(IntegrityError):
        async with database() as db:
            await db.execute(delete(Chart).where(Chart.id == "jupyterlab"))
            await db.commit()


async def test_two_releases_cannot_share_a_helm_release_name(database):
    await _store(database, _chart())
    await _store(database, _release())

    with pytest.raises(IntegrityError):
        await _store(database, _release())


async def test_a_helm_release_name_longer_than_helm_allows_is_rejected(database):
    await _store(database, _chart())

    with pytest.raises(DBAPIError):
        await _store(database, _release(helm_release_name="a" * 54))


@pytest_asyncio.fixture
async def client(database, helm, aii):
    async def _session_per_request():
        async with database() as db:
            yield db

    app.dependency_overrides[get_db] = _session_per_request
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def test_a_registered_chart_is_stored_with_its_file(client, database):
    chart_bytes = pack_folder()

    response = await register(client, chart_bytes)

    assert response.status_code == 201
    async with database() as db:
        stored = await db.get(Chart, "jupyterlab", options=[undefer(Chart.chart_archive)])
    assert stored.chart_archive == chart_bytes
    assert stored.content == json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text())


async def test_two_registrations_of_one_id_at_the_same_time_store_one_chart(client, database):
    chart_bytes = pack_folder()

    responses = await asyncio.gather(*(register(client, chart_bytes) for _ in range(5)))

    assert sorted(response.status_code for response in responses) == [201, 409, 409, 409, 409]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Chart)) == 1


async def test_a_chart_is_unregistered(client, database):
    await register(client, pack_folder())

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 204
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is None


async def test_a_chart_with_a_release_is_not_unregistered(client, database):
    await register(client, pack_folder())
    await _store(database, _release())

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 409
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is not None


async def test_a_release_stored_during_the_unregistration_keeps_the_chart(client, database, monkeypatch):
    await register(client, pack_folder())
    await _store(database, _release())

    async def no_releases_yet(db, chart_id):
        return False

    monkeypatch.setattr(crud, "chart_has_releases", no_releases_yet)

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 409
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is not None


async def test_registered_charts_are_listed_by_id(client):
    await register(client, pack_folder(), chart_id="jupyterlab-b")
    await register(client, pack_folder(), chart_id="jupyterlab-a")

    response = await client.get("/v1/charts")

    assert response.status_code == 200
    assert [chart["id"] for chart in response.json()] == ["jupyterlab-a", "jupyterlab-b"]


async def test_a_chart_is_read_by_its_id(client):
    registered = (await register(client, pack_folder())).json()

    response = await client.get("/v1/charts/jupyterlab")

    assert response.status_code == 200
    assert response.json() == registered
    assert (await client.get("/v1/charts/unknown")).status_code == 404


async def _install(client, name="my-notebook", project_id=None):
    return await client.post(
        "/v1/releases",
        json={"chart_id": "jupyterlab", "name": name, "project_id": str(project_id or uuid4()), "parameters": {}},
    )


async def test_a_release_is_installed_and_stored(client, database):
    await register(client, pack_folder())

    response = await _install(client)

    assert response.status_code == 201
    async with database() as db:
        stored = await db.scalar(select(Release))
    assert str(stored.id) == response.json()["id"]
    assert stored.namespace == NAMESPACE


async def test_installs_with_one_name_at_the_same_time_are_all_stored(client, database):
    await register(client, pack_folder())
    project_id = uuid4()

    responses = await asyncio.gather(*(_install(client, project_id=project_id) for _ in range(5)))

    assert [response.status_code for response in responses] == [201] * 5
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 5


async def test_a_chart_that_is_not_multi_deployable_is_installed_once_in_a_project(client, database):
    content = json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text()) | {"multi_deployable": False}
    chart = Chart(id="jupyterlab", name="jupyterlab", version="4.3.0", content=content, chart_archive=pack_folder())
    await _store(database, chart)
    project_id = uuid4()

    first = await _install(client, project_id=project_id)
    second = await _install(client, project_id=project_id)
    other_project = await _install(client)

    assert [first.status_code, second.status_code, other_project.status_code] == [201, 409, 201]


async def test_installs_of_a_chart_that_is_not_multi_deployable_at_the_same_time_store_one_release(
    client, database, monkeypatch
):
    create_release = crud.create_release

    async def slow_create_release(db, release):
        await asyncio.sleep(0.2)
        await create_release(db, release)

    monkeypatch.setattr(crud, "create_release", slow_create_release)
    content = json.loads((EXAMPLE_DIR / "helm-chart-content.json").read_text()) | {"multi_deployable": False}
    chart = Chart(id="jupyterlab", name="jupyterlab", version="4.3.0", content=content, chart_archive=pack_folder())
    await _store(database, chart)
    project_id = uuid4()

    responses = await asyncio.gather(
        *(_install(client, name=f"notebook-{number}", project_id=project_id) for number in range(5))
    )

    assert sorted(response.status_code for response in responses) == [201, 409, 409, 409, 409]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 1


async def test_no_database_connection_is_held_while_helm_and_aii_work(client, database, helm, aii, monkeypatch):
    held = {}

    def _count_connections(service, method):
        original = getattr(service, method)

        async def _counting(*args, **kwargs):
            held[method] = database.kw["bind"].pool.checkedout()
            return await original(*args, **kwargs)

        monkeypatch.setattr(service, method, _counting)

    for method in ("lint", "dry_run", "install", "status", "uninstall"):
        _count_connections(helm, method)
    _count_connections(aii, "get_project")

    assert (await register(client, pack_folder())).status_code == 201
    release = await _install(client)
    assert release.status_code == 201
    release_url = f"/v1/releases/{release.json()['id']}"
    assert (await client.get(f"{release_url}/status")).json() == {"status": "deployed"}
    assert held == {"lint": 0, "get_project": 0, "dry_run": 0, "install": 0, "status": 0}

    assert (await client.delete(release_url)).status_code == 204
    assert held == {"lint": 0, "get_project": 0, "dry_run": 0, "install": 0, "status": 0, "uninstall": 0}


@pytest.mark.parametrize("is_registered_again", [False, True])
async def test_a_chart_that_changes_during_an_install_is_not_installed(
    client, database, helm, monkeypatch, is_registered_again
):
    chart_bytes = pack_folder()
    other_chart_bytes = gzip.compress(gzip.decompress(chart_bytes), compresslevel=1)
    await register(client, chart_bytes)
    dry_run = helm.dry_run

    async def _change_chart_and_dry_run(*args, **kwargs):
        assert (await client.delete("/v1/charts/jupyterlab")).status_code == 204
        if is_registered_again:
            assert (await register(client, other_chart_bytes)).status_code == 201
        return await dry_run(*args, **kwargs)

    monkeypatch.setattr(helm, "dry_run", _change_chart_and_dry_run)

    response = await _install(client)

    assert response.status_code == 409
    assert "install" not in [call.method for call in helm.calls]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 0


async def test_a_chart_is_not_unregistered_while_a_release_of_it_is_stored(client, database, monkeypatch):
    await register(client, pack_folder())
    create_release = crud.create_release
    unregistrations = []

    async def _create_release_after_unregistration_started(db, release):
        unregistrations.append(asyncio.create_task(client.delete("/v1/charts/jupyterlab")))
        # The unregistration needs some time to reach the lock before the release is stored.
        await asyncio.sleep(0.2)
        await create_release(db, release)

    monkeypatch.setattr(crud, "create_release", _create_release_after_unregistration_started)

    response = await _install(client)

    assert response.status_code == 201
    [unregistration] = await asyncio.gather(*unregistrations)
    assert unregistration.status_code == 409


async def test_releases_are_listed_oldest_install_first_and_for_one_project(client):
    await register(client, pack_folder())
    project_id = uuid4()
    first = (await _install(client, name="first-notebook", project_id=project_id)).json()
    other_project = (await _install(client)).json()
    second = (await _install(client, name="second-notebook", project_id=project_id)).json()

    all_releases = await client.get("/v1/releases")
    project_releases = await client.get("/v1/releases", params={"project_id": str(project_id)})

    assert [release["id"] for release in all_releases.json()] == [first["id"], other_project["id"], second["id"]]
    assert project_releases.json() == [first, second]


async def test_a_release_is_read_by_its_id(client):
    await register(client, pack_folder())
    installed = (await _install(client)).json()

    response = await client.get(f"/v1/releases/{installed['id']}")

    assert response.status_code == 200
    assert response.json() == installed
    assert (await client.get(f"/v1/releases/{uuid4()}")).status_code == 404


async def test_a_chart_is_unregistered_after_its_release_is_uninstalled(client, database):
    await register(client, pack_folder())
    release = (await _install(client)).json()
    assert (await client.delete("/v1/charts/jupyterlab")).status_code == 409

    response = await client.delete(f"/v1/releases/{release['id']}")

    assert response.status_code == 204
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 0
    assert (await client.delete("/v1/charts/jupyterlab")).status_code == 204


async def test_a_release_is_not_uninstalled_while_its_install_runs(client, database, helm, monkeypatch):
    await register(client, pack_folder())
    install = helm.install
    uninstalls = []

    async def _uninstall_and_install(*args, **kwargs):
        [release] = (await client.get("/v1/releases")).json()
        uninstalls.append(await client.delete(f"/v1/releases/{release['id']}"))
        return await install(*args, **kwargs)

    monkeypatch.setattr(helm, "install", _uninstall_and_install)

    installed = await _install(client)

    assert installed.status_code == 201
    assert [response.status_code for response in uninstalls] == [409]
    release_url = f"/v1/releases/{installed.json()['id']}"
    assert (await client.get(release_url)).json() == installed.json()
    assert (await client.delete(release_url)).status_code == 204
    assert helm.releases == {}


async def test_two_uninstalls_of_a_release_at_the_same_time_both_succeed(client, database, helm, monkeypatch):
    await register(client, pack_folder())
    release = (await _install(client)).json()
    uninstall = helm.uninstall
    both_started = asyncio.Barrier(2)

    async def _uninstall_together(*args, **kwargs):
        await asyncio.wait_for(both_started.wait(), timeout=10)
        return await uninstall(*args, **kwargs)

    monkeypatch.setattr(helm, "uninstall", _uninstall_together)

    responses = await asyncio.gather(*(client.delete(f"/v1/releases/{release['id']}") for _ in range(2)))

    assert [response.status_code for response in responses] == [204, 204]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 0


async def test_a_release_is_pending_while_its_install_runs(client, helm, monkeypatch):
    await register(client, pack_folder())
    install = helm.install
    statuses = []

    async def _read_status_and_install(*args, **kwargs):
        [release] = (await client.get("/v1/releases")).json()
        statuses.append((await client.get(f"/v1/releases/{release['id']}/status")).json())
        return await install(*args, **kwargs)

    monkeypatch.setattr(helm, "install", _read_status_and_install)

    release = (await _install(client)).json()

    assert statuses == [{"status": "pending"}]
    assert (await client.get(f"/v1/releases/{release['id']}/status")).json() == {"status": "deployed"}


async def test_the_status_of_a_release_that_is_uninstalled_during_the_call_answers_404(client, helm, monkeypatch):
    await register(client, pack_folder())
    release_url = f"/v1/releases/{(await _install(client)).json()['id']}"
    status = helm.status

    async def _uninstall_and_read_status(*args, **kwargs):
        monkeypatch.setattr(helm, "status", status)
        assert (await client.delete(release_url)).status_code == 204
        return await status(*args, **kwargs)

    monkeypatch.setattr(helm, "status", _uninstall_and_read_status)

    response = await client.get(f"{release_url}/status")

    assert response.status_code == 404
