import functools
import json
from typing import AsyncGenerator

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session
from app.utils import ConnectionManager


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session


def get_project_id(request: Request) -> str:
    """Return the id of the project in the trusted `Project` header, which auth-backend sets from the /project/<id>/ URL prefix."""
    project_header = request.headers.get("Project")
    if not project_header:
        raise HTTPException(status_code=400, detail="Missing Project header")
    try:
        project = json.loads(project_header)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid Project header")
    if not isinstance(project, dict) or not isinstance(project.get("id"), str) or not project["id"]:
        raise HTTPException(status_code=400, detail="Invalid Project header")
    return project["id"]


## Check if needed TODO
@functools.lru_cache()
def get_connection_manager() -> ConnectionManager:
    return ConnectionManager()


def require_dev_mode() -> None:
    if not settings.DEV_MODE:
        raise HTTPException(
            status_code=403,
            detail="Creating new versions of workflows is only allowed when DEV_MODE=True.",
        )
