"""Status codes of the POST routes (issue #2233).

A project without non-system users is not an error: the project route answers
200 as usual, with an empty receivers list. Real errors (unknown project,
AII down) are still reported.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from app.dependencies import get_access_service, get_async_db, get_connection_manager
from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)
PROJECT_ID = "63e83595-ff7c-496a-b254-84d3d777fc7a"
BODY = {"title": "Model download", "description": "finished"}


@pytest.fixture
def fake():
    """Fake DB, websocket manager and AII. Set `fake.aii.fetch_user_ids` per test."""

    async def refresh(notification):
        notification.id = uuid4()
        notification.timestamp = datetime.now(timezone.utc)
        notification.receviers_read = {}

    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock(side_effect=refresh))
    con_mgr = MagicMock(notify_new_notification=AsyncMock())
    aii = MagicMock(fetch_user_ids=AsyncMock(), user_exists=AsyncMock(return_value=True))

    async def override_db():
        yield db

    app.dependency_overrides[get_async_db] = override_db
    app.dependency_overrides[get_connection_manager] = lambda: con_mgr
    app.dependency_overrides[get_access_service] = lambda: aii
    yield SimpleNamespace(db=db, con_mgr=con_mgr, aii=aii)
    app.dependency_overrides.clear()


# --- POST /v2/{project_id} ----------------------------------------------------


def test_project_with_users_stores_notification(fake):
    fake.aii.fetch_user_ids.return_value = ["alice", "bob"]

    response = client.post(f"/v2/{PROJECT_ID}", json=BODY)

    assert response.status_code == 200
    assert response.json()["receivers"] == ["alice", "bob"]
    fake.db.add.assert_called_once()
    fake.con_mgr.notify_new_notification.assert_awaited_once()


def test_project_with_only_system_users_succeeds_with_no_receivers(fake):
    fake.aii.fetch_user_ids.return_value = []

    response = client.post(f"/v2/{PROJECT_ID}", json=BODY)

    assert response.status_code == 200
    assert response.json()["receivers"] == []


def test_unknown_project_returns_404(fake):
    fake.aii.fetch_user_ids.return_value = None

    response = client.post(f"/v2/{PROJECT_ID}", json=BODY)

    assert response.status_code == 404


def test_aii_failure_returns_502(fake):
    fake.aii.fetch_user_ids.side_effect = RuntimeError("AII down")

    response = client.post(f"/v2/{PROJECT_ID}", json=BODY)

    assert response.status_code == 502


# --- POST /v2/{project_id}/{user_id} ------------------------------------------


def test_user_in_project_gets_notification(fake):
    fake.aii.fetch_user_ids.return_value = ["alice"]

    response = client.post(f"/v2/{PROJECT_ID}/alice", json=BODY)

    assert response.status_code == 200
    assert response.json()["receivers"] == ["alice"]


@pytest.mark.parametrize("project_users", [["bob"], []])
def test_user_not_in_project_returns_404(fake, project_users):
    """404 makes the client fall back to POST /v2/ without project context.

    This must also hold when the project has only system users, otherwise an
    explicitly addressed user would silently get nothing.
    """
    fake.aii.fetch_user_ids.return_value = project_users

    response = client.post(f"/v2/{PROJECT_ID}/alice", json=BODY)

    assert response.status_code == 404
    fake.db.add.assert_not_called()
