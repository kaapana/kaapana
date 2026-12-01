# The environment and the import path must be set before the app modules are imported.
# ruff: noqa: E402
import os
import sys
from pathlib import Path

FILES = Path(__file__).resolve().parent.parent

# The app reads its settings on import. Its own engine never connects in the tests.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
sys.path.insert(0, str(FILES))

import pytest
import pytest_asyncio
from alembic.config import Config
from app import helm
from app.dependencies import get_db
from app.main import app
from app.models import Base
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

FAKE_HELM = Path(__file__).parent / "fake_helm.py"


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
def fake_helm(tmp_path, monkeypatch):
    monkeypatch.setattr(helm, "HELM_PATH", str(FAKE_HELM))
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))


@pytest.fixture
def alembic_config():
    """A configuration without an ini file, so that alembic leaves the logging of the tests alone."""
    config = Config()
    config.set_main_option("script_location", str(FILES / "alembic"))
    return config
