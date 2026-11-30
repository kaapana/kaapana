"""Who calls, and what a request may do with an entity's bytes.

Every route but /health requires a valid Keycloak token. data-api decides which entities the caller may read and
names each one's home project: storage-api asks it with the caller's token and ``Project`` header, so an entity it
does not return answers 404. storage-api then checks the ``kaapana.ai/data`` right in that project, narrowed by the
header as well (``data_api_auth``); without it the request answers 403. An entity without a home project (legacy)
is an unscoped admin's only, as in data-api.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional
from uuid import UUID

from data_api_auth import Caller, Forbidden, Right, caller_from_claims, extract_token, parse_project_header
from data_api_auth import resolve_scope as _resolve_scope
from data_api_auth.verify import InvalidToken, TokenVerifier
from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection

from app.config import get_settings


@lru_cache
def get_token_verifier() -> TokenVerifier:
    # Built at the first request, so the service starts while Keycloak is down; a failed build is not cached.
    settings = get_settings()
    return TokenVerifier.from_openid_configuration(
        settings.openid_config_url, audience=settings.openid_audience, ca_file=settings.openid_ca_file
    )


def _unauthenticated() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Missing or invalid access token", headers={"WWW-Authenticate": "Bearer"}
    )


def _token(connection: HTTPConnection) -> Optional[str]:
    return extract_token(connection.headers.get("authorization"), connection.headers.get("x-forwarded-access-token"))


def token_claims(connection: HTTPConnection) -> dict[str, Any]:
    """A plain def, so the blocking JWKS fetch runs in a worker thread."""
    token = _token(connection)
    if token is not None:
        try:
            return get_token_verifier().verify(token)
        except (InvalidToken, ValueError):
            pass
    raise _unauthenticated()


async def authenticate(claims: dict[str, Any] = Depends(token_claims)) -> Caller:
    try:
        return caller_from_claims(claims)
    except ValueError:
        raise _unauthenticated() from None


@dataclass(frozen=True)
class Access:
    caller: Caller
    project: Optional[UUID]
    """The ``Project`` header's project."""
    token: str
    """The verified token; data-api gets this one, so both services decide on the same identity."""

    def require(self, right: Right, entity_id: UUID, project: Optional[str]) -> None:
        """Pass if ``right`` is held in ``project``, the home project data-api named for the entity."""
        try:
            scope = _resolve_scope(self.caller, right, self.project)
        except Forbidden as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if scope is None:
            return
        if project is None:
            raise HTTPException(status_code=404, detail=f"Entity {entity_id} not found")
        if project not in {str(p) for p in scope}:
            raise HTTPException(status_code=403, detail=f"{right.name} is not granted in project {project}")

    def require_admin(self, action: str) -> None:
        if not self.caller.is_admin:
            raise HTTPException(status_code=403, detail=f"Only admins may {action}")


async def get_access(connection: HTTPConnection, caller: Caller = Depends(authenticate)) -> Access:
    try:
        project = parse_project_header(connection.headers.get("project"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Project header: {exc}") from exc
    return Access(caller, project, _token(connection))
