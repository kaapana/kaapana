"""Who calls, and which entities a request may touch.

Every route but /health requires a valid Keycloak token. An entity belongs to the project in its
``permissions`` entry; one without that entry is visible to an unscoped admin only. Rights come from the
token (``data_api_auth``), and a ``Project`` header narrows them to one project. An entity the caller cannot
read answers 404 like an unknown id; a readable one without the needed right answers 403.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from uuid import UUID

from app.config import get_settings
from app.db.models import DataEntityORM, MetadataEntryORM
from app.models.domain import DataEntity, MetadataEntry
from app.system_schemas import PERMISSIONS_SCHEMA_KEY
from data_api_auth import Caller, Forbidden, Right, caller_from_claims, extract_token, parse_project_header, require
from data_api_auth import resolve_scope as _resolve_scope
from data_api_auth.verify import InvalidToken, TokenVerifier
from fastapi import Depends, HTTPException
from sqlalchemy import Select, and_, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import ScalarSelect
from starlette.requests import HTTPConnection

# Literals, not bind parameters: a generic plan matches the partial index of migration 0013 only on these.
_PERMISSIONS = literal_column(f"'{PERMISSIONS_SCHEMA_KEY}'")
_PROJECT = literal_column("'project'")

ENTITY_NOT_FOUND = "Entity not found"


@lru_cache
def get_token_verifier() -> TokenVerifier:
    # Built at the first request, so the service starts while Keycloak is down; a failed build is not cached.
    settings = get_settings()
    return TokenVerifier.from_openid_configuration(
        settings.OPENID_CONFIG_URL, audience=settings.OPENID_AUDIENCE, ca_file=settings.OPENID_CA_FILE
    )


def _unauthenticated() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Missing or invalid access token", headers={"WWW-Authenticate": "Bearer"}
    )


def token_claims(connection: HTTPConnection) -> dict[str, Any]:
    """A plain def, so the blocking JWKS fetch runs in a worker thread; HTTPConnection serves the WebSocket too."""
    token = extract_token(connection.headers.get("authorization"), connection.headers.get("x-forwarded-access-token"))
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
    project: UUID | None
    """The ``Project`` header's project."""

    def scope(self, right: Right) -> frozenset[UUID] | None:
        """Projects whose entities the request may touch with ``right``; None: all, those without one too."""
        try:
            return _resolve_scope(self.caller, right, self.project)
        except Forbidden as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    def require(self, right: Right, project: UUID, *, narrowed: bool = True) -> None:
        try:
            require(self.caller, right, project, self.project if narrowed else None)
        except Forbidden as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    def require_admin(self, action: str) -> None:
        if not self.caller.is_admin:
            raise HTTPException(status_code=403, detail=f"Only admins may {action}")


async def get_access(connection: HTTPConnection, caller: Caller = Depends(authenticate)) -> Access:
    try:
        return Access(caller, parse_project_header(connection.headers.get("project")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Project header: {exc}") from exc


def _project_of(entry: Any) -> ColumnElement[str]:
    return entry.data.op("->>")(_PROJECT)


def in_scope(entity_id: ColumnElement[Any], scope: frozenset[UUID]) -> ColumnElement[bool]:
    """``entity_id`` belongs to a project in ``scope``; callers omit it for an unrestricted (None) scope."""
    permissions = aliased(MetadataEntryORM)
    projects = sorted(str(project) for project in scope)
    homes = select(permissions.entity_id).where(permissions.key == _PERMISSIONS, _project_of(permissions).in_(projects))
    return entity_id.in_(homes)


def home_project(entity_id: ColumnElement[Any]) -> ScalarSelect[str]:
    """The project of the entity ``entity_id`` names; NULL for a legacy one."""
    permissions = aliased(MetadataEntryORM)
    return (
        select(_project_of(permissions))
        .where(permissions.entity_id == entity_id, permissions.key == _PERMISSIONS)
        .scalar_subquery()
    )


def restrict(stmt: Select, scope: frozenset[UUID] | None) -> Select:
    """``stmt`` over data_entities, limited to the entities in ``scope``."""
    return stmt if scope is None else stmt.where(in_scope(DataEntityORM.id, scope))


def _covers(scope: frozenset[UUID] | None, project: str | None) -> bool:
    return scope is None or project in {str(p) for p in scope}


async def require_entity_access(
    db: AsyncSession, access: Access, entity_id: UUID, right: Right = Right.METADATA_READ, *, narrowed: bool = True
) -> str | None:
    """The entity's project, once it is readable (else 404) and ``right`` is held there (else 403); unless
    ``narrowed``, both by the token alone, without the Project header.

    A column query: loading the entity would leave the request's session a projected copy (see
    ``_entity_select``). Writes of the entity or its metadata call it after ``lock_entity``, so no move slips
    in between; link writes take no lock, as a move racing one ends as if the link had been written first.
    """
    if not narrowed:
        access = Access(access.caller, None)
    permissions = aliased(MetadataEntryORM)
    home = and_(permissions.entity_id == DataEntityORM.id, permissions.key == _PERMISSIONS)
    stmt = select(_project_of(permissions)).select_from(DataEntityORM).outerjoin(permissions, home)
    row = (await db.execute(stmt.where(DataEntityORM.id == entity_id))).one_or_none()
    if row is None or not _covers(access.scope(Right.METADATA_READ), row[0]):
        raise HTTPException(status_code=404, detail=ENTITY_NOT_FOUND)
    if right is not Right.METADATA_READ and not _covers(access.scope(right), row[0]):
        raise HTTPException(status_code=403, detail=f"{right.name} is not granted in project {row[0]}")
    return row[0]


def permissions_project(entry: MetadataEntry) -> UUID:
    """The entry's project.

    Only the canonical form, as the scope predicate compares text: rewriting another form would make an ensure
    whose ``where`` names the project as sent never match its own entity.
    """
    value = entry.data.get("project")
    try:
        project = UUID(value) if isinstance(value, str) else None
    except ValueError:
        project = None
    if project is None or str(project) != value:
        raise HTTPException(status_code=400, detail="permissions.project must be a project UUID in canonical form")
    return project


def stamp_new_entity(entity: DataEntity, access: Access) -> UUID:
    """Gives a new entity its ``permissions`` from the body or the Project header; returns its project.

    A non-admin becomes its owner; an admin may name another.
    """
    entry = next((m for m in entity.metadata if m.key == PERMISSIONS_SCHEMA_KEY), None)
    if entry is None:
        if access.project is None:
            raise HTTPException(
                status_code=400, detail="A new entity needs a project: a permissions entry or a Project header"
            )
        entry = MetadataEntry(
            key=PERMISSIONS_SCHEMA_KEY, data={"project": str(access.project), "owner": access.caller.sub}
        )
        entity.metadata.append(entry)
    project = permissions_project(entry)
    if not access.caller.is_admin:
        entry.data["owner"] = access.caller.sub
    access.require(Right.METADATA_WRITE, project)
    return project
