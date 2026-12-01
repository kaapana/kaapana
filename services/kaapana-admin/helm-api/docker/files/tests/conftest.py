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
from app import helm
from app.main import app
from httpx import ASGITransport, AsyncClient

FAKE_HELM = Path(__file__).parent / "fake_helm.py"


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
        yield test_client


@pytest.fixture
def fake_helm(tmp_path, monkeypatch):
    monkeypatch.setattr(helm, "HELM_PATH", str(FAKE_HELM))
    monkeypatch.setenv("FAKE_HELM_STATE", str(tmp_path / "releases.json"))
