import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.config import settings
from app.models import ApplicationVersion, Base, EnabledApplication
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.helpers import put, register, registration

DATABASE_URL = os.environ.get("HELM_API_TEST_DATABASE_URL")
PROJECT = "0b1e8f0a-5c1d-4f6e-9a57-3d2c8e4b7a11"

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(DATABASE_URL is None, reason="HELM_API_TEST_DATABASE_URL is not set."),
    pytest.mark.usefixtures("fake_helm"),
]


@pytest_asyncio.fixture
async def schema(monkeypatch):
    """An empty schema that every connection of the test uses as its only search path, so other data stays untouched."""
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
async def database(schema):
    engine = create_async_engine(DATABASE_URL)
    async with engine.begin() as connection:
        assert await connection.scalar(text("SELECT current_schema()")) == schema, "not in the test schema"
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _run_together(monkeypatch, method):
    """Hold the next two calls of a session method until both sessions hold a connection, then run both."""
    barrier = asyncio.Barrier(2)
    original = getattr(AsyncSession, method)

    async def _when_both_are_connected(db, *args, **kwargs):
        await db.connection()
        async with asyncio.timeout(10):
            await barrier.wait()
        return await original(db, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, method, _when_both_are_connected)


async def _count(database, model):
    async with database() as db:
        return await db.scalar(select(func.count()).select_from(model))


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
    assert column_types["application_versions.chart_archive"] == "bytea"
    assert column_types["enabled_applications.project_id"] == "uuid"


async def test_the_same_registration_at_the_same_moment_is_stored_once(client, database, monkeypatch):
    _run_together(monkeypatch, "flush")

    responses = await asyncio.gather(register(client), register(client))

    assert sorted(response.status_code for response in responses) == [200, 201]
    assert await _count(database, ApplicationVersion) == 1


async def test_two_contents_registered_at_the_same_moment_answer_201_and_409(client, database, monkeypatch):
    _run_together(monkeypatch, "flush")

    responses = await asyncio.gather(register(client), register(client, description="A changed description."))

    assert sorted(response.status_code for response in responses) == [201, 409]
    assert await _count(database, ApplicationVersion) == 1


async def test_two_enables_at_the_same_moment_both_succeed(client, database, monkeypatch):
    await register(client)
    _run_together(monkeypatch, "merge")

    responses = await asyncio.gather(
        client.put(f"/v1/projects/{PROJECT}/enabled-applications/jupyterlab"),
        client.put(f"/v1/projects/{PROJECT}/enabled-applications/jupyterlab"),
    )

    assert [response.status_code for response in responses] == [204, 204]
    assert await _count(database, EnabledApplication) == 1


async def test_the_archive_comes_back_as_it_was_sent(client, database):
    body = registration()

    await put(client, body)

    async with database() as db:
        assert await db.scalar(select(ApplicationVersion.chart_archive)) == body


async def test_a_project_id_in_upper_case_is_found_in_lower_case(client):
    await register(client)

    await client.put(f"/v1/projects/{PROJECT.upper()}/enabled-applications/jupyterlab")

    assert (await client.get("/v1/applications/jupyterlab")).json()["enabled_project_ids"] == [PROJECT]
    assert len((await client.get("/v1/applications", params={"project_id": PROJECT})).json()) == 1
