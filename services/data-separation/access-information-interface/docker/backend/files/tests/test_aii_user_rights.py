import asyncio
import sys
import uuid
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

FILES_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FILES_DIR))

from app.aii.crud import get_user_rights  # noqa: E402
from app.models import Base, Projects, Rights, Roles, UsersProjectsRoles  # noqa: E402

KEYCLOAK_ID = "user-1"
RIGHTS = {
    ("kaapana.ai/metadata", "read"),
    ("kaapana.ai/metadata", "write"),
    ("kaapana.ai/data", "read"),
    ("kaapana.ai/data", "write"),
    ("kaapana.ai/applications", "open"),
}


class _AsyncSession:
    """Awaitable execute over a sync session, so in-memory SQLite needs no async driver."""

    def __init__(self, session: Session):
        self._session = session

    async def execute(self, stmt):
        return self._session.execute(stmt)


def test_archived_project_loses_write_rights_only():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    archived, active = uuid.uuid4(), uuid.uuid4()
    with Session(engine) as session:
        role = Roles(name="scientist", description="")
        role.rights = [Rights(name=f"{k} {v}", description="", claim_key=k, claim_value=v) for k, v in RIGHTS]
        session.add_all(
            [
                role,
                Projects(id=archived, name="archived", description="", is_archived=True),
                Projects(id=active, name="active", description=""),
            ]
        )
        session.flush()
        session.add_all(
            [UsersProjectsRoles(project_id=p, role_id=role.id, keycloak_id=KEYCLOAK_ID) for p in (archived, active)]
        )
        session.commit()

        rows = asyncio.run(get_user_rights(_AsyncSession(session), KEYCLOAK_ID))

    by_project = {}
    for row in rows:
        by_project.setdefault(row.project_id, set()).add((row.claim_key, row.claim_value))
    assert by_project[active] == RIGHTS
    assert by_project[archived] == RIGHTS - {("kaapana.ai/metadata", "write"), ("kaapana.ai/data", "write")}
