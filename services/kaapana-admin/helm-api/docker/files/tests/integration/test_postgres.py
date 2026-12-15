import asyncio
import io
import json
import os
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app import crud
from app.aii import AiiProject
from app.config import settings
from app.dependencies import get_aii, get_db
from app.main import app
from app.models import Base, Chart, Release
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, delete, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import undefer

DATABASE_URL = os.environ.get("HELM_API_TEST_DATABASE_URL")
EXAMPLE = Path(__file__).resolve().parent.parent / "examples/jupyterlab/helm-chart-content"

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


def _release(chart_id="jupyterlab", helm_release_name="jupyterlab-1", name="My notebook", project_id=None):
    return Release(
        id=uuid4(),
        chart_id=chart_id,
        name=name,
        helm_release_name=helm_release_name,
        namespace="project-a",
        parameters={},
        installed_at=datetime.now(UTC),
        project_id=project_id or uuid4(),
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


async def test_two_releases_of_a_project_cannot_share_a_name(database):
    project_id = uuid4()
    await _store(database, _chart())
    await _store(database, _release(helm_release_name="jupyterlab-1", project_id=project_id))

    with pytest.raises(IntegrityError):
        await _store(database, _release(helm_release_name="jupyterlab-2", project_id=project_id))

    await _store(database, _release(helm_release_name="jupyterlab-3"))


async def test_a_release_keeps_the_reason_of_a_failure(database):
    release = _release()
    release.failure_reason = "helm cannot install the release"
    await _store(database, _chart())
    await _store(database, release)

    async with database() as db:
        stored = await db.get(Release, release.id)
    assert stored.failure_reason == "helm cannot install the release"


async def test_a_helm_release_name_longer_than_helm_allows_is_rejected(database):
    await _store(database, _chart())

    with pytest.raises(DBAPIError):
        await _store(database, _release(helm_release_name="a" * 54))


class _FixedAii:
    async def get_project(self, project_id):
        return AiiProject(namespace="site-a-project-12345678", is_archived=False)


@pytest_asyncio.fixture
async def client(database, helm):
    async def _session_per_request():
        async with database() as db:
            yield db

    app.dependency_overrides[get_db] = _session_per_request
    app.dependency_overrides[get_aii] = _FixedAii
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _pack_example():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for entry in sorted(EXAMPLE.iterdir()):
            tar.add(entry, arcname=entry.name)
    return buffer.getvalue()


async def _register(client, chart_bytes, chart_id="jupyterlab"):
    return await client.post(
        "/v1/charts",
        data={"chart_id": chart_id},
        files={"chart_file": ("chart.tar.gz", chart_bytes, "application/gzip")},
    )


async def test_a_registered_chart_is_stored_with_its_file(client, database):
    chart_bytes = _pack_example()

    response = await _register(client, chart_bytes)

    assert response.status_code == 201
    async with database() as db:
        stored = await db.get(Chart, "jupyterlab", options=[undefer(Chart.chart_archive)])
    assert stored.chart_archive == chart_bytes
    assert stored.content == json.loads((EXAMPLE / "helm-chart-content.json").read_text())


async def test_two_registrations_of_one_id_at_the_same_time_store_one_chart(client, database):
    chart_bytes = _pack_example()

    responses = await asyncio.gather(*(_register(client, chart_bytes) for _ in range(5)))

    assert sorted(response.status_code for response in responses) == [201, 409, 409, 409, 409]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Chart)) == 1


async def test_a_chart_is_unregistered(client, database):
    await _register(client, _pack_example())

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 204
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is None


async def test_a_chart_with_a_release_is_not_unregistered(client, database):
    await _register(client, _pack_example())
    await _store(database, _release())

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 409
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is not None


async def test_a_release_stored_during_the_unregistration_keeps_the_chart(client, database, monkeypatch):
    await _register(client, _pack_example())
    await _store(database, _release())

    async def no_releases_yet(db, chart_id):
        return False

    monkeypatch.setattr(crud, "chart_has_releases", no_releases_yet)

    response = await client.delete("/v1/charts/jupyterlab")

    assert response.status_code == 409
    async with database() as db:
        assert await db.get(Chart, "jupyterlab") is not None


async def test_registered_charts_are_listed_by_id(client):
    await _register(client, _pack_example(), chart_id="jupyterlab-b")
    await _register(client, _pack_example(), chart_id="jupyterlab-a")

    response = await client.get("/v1/charts")

    assert response.status_code == 200
    assert [chart["id"] for chart in response.json()] == ["jupyterlab-a", "jupyterlab-b"]


async def test_a_chart_is_read_by_its_id(client):
    registered = (await _register(client, _pack_example())).json()

    response = await client.get("/v1/charts/jupyterlab")

    assert response.status_code == 200
    assert response.json() == registered
    assert (await client.get("/v1/charts/unknown")).status_code == 404


async def _install(client, name="my-notebook", project_id=None, chart_id="jupyterlab"):
    return await client.post(
        "/v1/releases",
        json={"chart_id": chart_id, "name": name, "project_id": str(project_id or uuid4()), "parameters": {}},
    )


async def test_a_release_is_installed_and_stored(client, database):
    await _register(client, _pack_example())

    response = await _install(client)

    assert response.status_code == 201
    async with database() as db:
        stored = await db.scalar(select(Release))
    assert str(stored.id) == response.json()["id"]
    assert stored.namespace == "site-a-project-12345678"
    assert stored.failure_reason is None


async def test_installs_with_one_name_at_the_same_time_store_one_release(client, database):
    await _register(client, _pack_example())
    project_id = uuid4()

    responses = await asyncio.gather(*(_install(client, project_id=project_id) for _ in range(5)))

    assert sorted(response.status_code for response in responses) == [201, 409, 409, 409, 409]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 1


async def test_a_chart_that_is_not_multi_deployable_is_installed_once_in_a_project(client, database):
    content = json.loads((EXAMPLE / "helm-chart-content.json").read_text()) | {"multi_deployable": False}
    for chart_id in ("jupyterlab-a", "jupyterlab-b"):
        chart = Chart(id=chart_id, name="jupyterlab", version="4.3.0", content=content, chart_archive=_pack_example())
        await _store(database, chart)
    project_id = uuid4()

    first = await _install(client, chart_id="jupyterlab-a", project_id=project_id)
    second = await _install(client, name="second-notebook", chart_id="jupyterlab-b", project_id=project_id)
    other_project = await _install(client, chart_id="jupyterlab-b")

    assert [first.status_code, second.status_code, other_project.status_code] == [201, 409, 201]


async def test_installs_of_a_chart_that_is_not_multi_deployable_at_the_same_time_store_one_release(
    client, database, monkeypatch
):
    create_release = crud.create_release

    async def slow_create_release(db, release):
        await asyncio.sleep(0.2)
        await create_release(db, release)

    monkeypatch.setattr(crud, "create_release", slow_create_release)
    content = json.loads((EXAMPLE / "helm-chart-content.json").read_text()) | {"multi_deployable": False}
    chart = Chart(id="jupyterlab", name="jupyterlab", version="4.3.0", content=content, chart_archive=_pack_example())
    await _store(database, chart)
    project_id = uuid4()

    responses = await asyncio.gather(
        *(_install(client, name=f"notebook-{number}", project_id=project_id) for number in range(5))
    )

    assert sorted(response.status_code for response in responses) == [201, 409, 409, 409, 409]
    async with database() as db:
        assert await db.scalar(select(func.count()).select_from(Release)) == 1
