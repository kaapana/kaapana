import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.config import settings
from app.models import Base, Chart, Release
from sqlalchemy import Engine, delete, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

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
