# The environment and the import path must be set before the app modules are imported.
# ruff: noqa: E402
import os
import sys
from datetime import UTC
from pathlib import Path

FILES = Path(__file__).resolve().parent.parent

# The app reads its settings on import. Its own engine never connects in the tests.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.update(
    PLATFORM_HOSTNAME="kaapana.example",
    PLATFORM_PREFIX="site-a",
    SERVICES_NAMESPACE="services",
    ADMIN_NAMESPACE="admin",
    REGISTRY_URL="registry.example",
    BUILD_VERSION="0.7.0",
    PULL_POLICY="IfNotPresent",
    INTERNAL_CIDRS='["10.1.0.0/16"]',
    LEGACY_GLOBAL='{"registry_url": "registry.example"}',
)
sys.path.insert(0, str(FILES))

import pytest
import pytest_asyncio
from alembic.config import Config
from app.dependencies import get_aii, get_db, get_helm
from app.main import app
from app.models import Base, Release
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.pool import StaticPool

from tests.fake_aii import FakeAii
from tests.fake_helm_module import FakeHelm


@event.listens_for(Release, "load")
def _restore_the_time_zone(release, context):
    """SQLite does not keep the time zone of a timestamp, but Postgres does."""
    if release.installed_at.tzinfo is None:
        set_committed_value(release, "installed_at", release.installed_at.replace(tzinfo=UTC))


@pytest_asyncio.fixture
async def database():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def client(database):
    async def _session_per_request():
        async with database() as db:
            yield db

    app.dependency_overrides[get_db] = _session_per_request
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def alembic_config():
    """Alembic gets no ini file here, because it would set up logging from it and replace the logging of the tests."""
    config = Config()
    config.set_main_option("script_location", str(FILES / "alembic"))
    return config


@pytest.fixture
def helm(monkeypatch):
    """A test that requests this fixture gives the routes a fake helm module.

    The test sets results on the fake and reads its calls.
    """
    fake = FakeHelm()
    monkeypatch.setitem(app.dependency_overrides, get_helm, lambda: fake)
    return fake


@pytest.fixture
def aii(monkeypatch):
    """A test that requests this fixture gives the routes a fake AII. The test sets projects or an error on it."""
    fake = FakeAii()
    monkeypatch.setitem(app.dependency_overrides, get_aii, lambda: fake)
    return fake
