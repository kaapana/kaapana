"""
GET /client/datasets/all: every dataset of the project, private ones of all users included, admins only.

fastapi and the platform services are stubbed like in test_monitoring_query.py; the query runs against SQLite.
"""

import datetime
import os
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

FILES_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FILES_DIR))

# app.database creates its engine at import time
os.environ.setdefault("DATABASE_URL", "sqlite://")

# Stub heavy dependencies not installed in the test environment
for mod in (
    "app.config",
    "app.dependencies",
    "app.datasets.utils",
    "app.middlewares",
    "app.workflows.utils",
    "cryptography",
    "cryptography.fernet",
    "fastapi",
    "fastapi.responses",
    "httpx",
    "jsonschema",
    "jsonschema.exceptions",
    "minio",
    "minio.error",
    "psycopg2",
    "psycopg2.errors",
    "starlette",
    "starlette.responses",
):
    sys.modules.setdefault(mod, MagicMock())


class HTTPExceptionStub(Exception):
    def __init__(self, status_code, detail=None):
        super().__init__(detail)
        self.status_code = status_code


fastapi_stub = sys.modules["fastapi"]
fastapi_stub.APIRouter.return_value.get.return_value = lambda fn: fn
fastapi_stub.HTTPException = HTTPExceptionStub

from app.workflows import models  # noqa: E402
from app.workflows.routers import client  # noqa: E402

PROJECT_ID = uuid.uuid4()
OTHER_PROJECT_ID = uuid.uuid4()
DATASETS = [
    ("shared", "alice", "project"),
    ("alice-private", "alice", "private"),
    ("bob-private", "bob", "private"),
]


@pytest.fixture
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    models.Base.metadata.create_all(
        engine, tables=[models.Identifier.__table__, models.Dataset.__table__, models.identifiers2dataset]
    )
    session = sessionmaker(bind=engine)()
    now = datetime.datetime.now(datetime.timezone.utc)
    for project_id in (PROJECT_ID, OTHER_PROJECT_ID):
        for name, username, access_level in DATASETS:
            session.add(
                models.Dataset(
                    name=name,
                    username=username,
                    access_level=access_level,
                    project_id=project_id,
                    time_created=now,
                    time_updated=now,
                    identifiers=[models.Identifier(id=f"{project_id}.{name}")],
                )
            )
    session.commit()
    yield session
    session.close()


def test_admin_gets_all_datasets_of_the_project_and_none_of_another(db):
    datasets = client.get_all_datasets(
        access_token={"realm_access": {"roles": ["admin"]}}, db=db, project={"id": PROJECT_ID}
    )

    assert sorted((d.name, d.username, d.access_level.value, d.identifiers) for d in datasets) == sorted(
        (name, username, access_level, [f"{PROJECT_ID}.{name}"]) for name, username, access_level in DATASETS
    )


# {} is what get_access_token returns without an x-forwarded-access-token header
@pytest.mark.parametrize("access_token", [{"realm_access": {"roles": ["user"]}}, {}], ids=["non-admin", "no-token"])
def test_non_admin_is_forbidden(db, access_token):
    with pytest.raises(client.HTTPException) as excinfo:
        client.get_all_datasets(access_token=access_token, db=db, project={"id": PROJECT_ID})
    assert excinfo.value.status_code == 403
