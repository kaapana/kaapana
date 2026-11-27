"""Caller identity and project scope from verified token claims, shared by data-api and storage-api.

The AII rights mapper puts each right into the token as `"<claim_key>": ["<claim_value>_<project_id>", ...]`.
Read and write are independent rights. A realm admin is unrestricted unless a `Project` header narrows the
request to one project; a non-admin is limited to the projects granting the right, and a header can only
narrow that set, never widen it.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID


class Right(Enum):
    METADATA_READ = ("kaapana.ai/metadata", "read")
    METADATA_WRITE = ("kaapana.ai/metadata", "write")
    DATA_READ = ("kaapana.ai/data", "read")
    DATA_WRITE = ("kaapana.ai/data", "write")


@dataclass(frozen=True)
class Caller:
    sub: str
    is_admin: bool
    projects: Mapping[Right, frozenset[UUID]]

    def projects_with(self, right: Right) -> frozenset[UUID]:
        return self.projects.get(right, frozenset())


class Forbidden(Exception):
    """The caller lacks the right in the requested project; services answer 403."""


def extract_token(authorization: str | None, forwarded_access_token: str | None) -> str | None:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return (forwarded_access_token or "").strip() or None


def caller_from_claims(claims: Mapping[str, Any]) -> Caller:
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub:
        raise ValueError("token has no subject")
    # `in` on a str would substring-match ("xadminx") and on a dict match keys.
    realm_access = claims.get("realm_access")
    roles = realm_access.get("roles") if isinstance(realm_access, dict) else None
    return Caller(
        sub=sub,
        is_admin=isinstance(roles, list) and "admin" in roles,
        projects={right: _granting_projects(claims.get(right.value[0]), right.value[1]) for right in Right},
    )


def _granting_projects(items: Any, claim_value: str) -> frozenset[UUID]:
    if not isinstance(items, list):
        return frozenset()
    projects = set()
    for item in items:
        if not isinstance(item, str):
            continue
        value, _, project = item.rpartition("_")
        if value != claim_value:
            continue
        try:
            projects.add(UUID(project))
        except ValueError:
            continue
    return frozenset(projects)


def parse_project_header(raw: str | None) -> UUID | None:
    if not raw:
        return None
    project = json.loads(raw)
    project_id = project.get("id") if isinstance(project, dict) else None
    if not isinstance(project_id, str):
        raise ValueError("Project header carries no project id")
    return UUID(project_id)


def resolve_scope(caller: Caller, right: Right, project: UUID | None) -> frozenset[UUID] | None:
    """Projects the request may touch with `right`; None means unrestricted."""
    if project is None:
        return None if caller.is_admin else caller.projects_with(right)
    if caller.is_admin or project in caller.projects_with(right):
        return frozenset({project})
    raise Forbidden(f"{right.name} is not granted in project {project}")


def require(caller: Caller, right: Right, project: UUID, header_project: UUID | None) -> None:
    scope = resolve_scope(caller, right, header_project)
    if scope is not None and project not in scope:
        raise Forbidden(f"{right.name} is not granted in project {project}")
