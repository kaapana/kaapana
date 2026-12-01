"""Who calls.

Every route but /health requires a token, which dicomweb-api passes on without reading it: it calls data-api and
storage-api with the caller's token and ``Project`` header, and they verify the token and enforce the project rights.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
from uuid import UUID

from data_api_auth import extract_token, parse_project_header
from fastapi import HTTPException
from starlette.requests import HTTPConnection


@dataclass(frozen=True)
class Access:
    token: str
    """The caller's token, which data-api and storage-api verify and decide on."""
    project: Optional[UUID]
    """The ``Project`` header's project."""


async def get_access(connection: HTTPConnection) -> Access:
    token = extract_token(connection.headers.get("authorization"), connection.headers.get("x-forwarded-access-token"))
    if token is None:
        raise HTTPException(status_code=401, detail="Missing access token", headers={"WWW-Authenticate": "Bearer"})
    try:
        project = parse_project_header(connection.headers.get("project"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Project header: {exc}") from exc
    return Access(token, project)
