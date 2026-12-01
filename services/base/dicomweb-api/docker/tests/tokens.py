"""Access tokens for the tests: unsigned, as the app passes them on unread and the fakes of data-api and storage-api
only read the rights in them."""

from __future__ import annotations

import json
from collections.abc import Iterable

import jwt


def token(
    sub: str = "test-user", *, admin: bool = False, read: Iterable[str] = (), write: Iterable[str] = (), **claims
) -> str:
    """A token of a user, or of an admin, with metadata ``read``/``write`` rights in those projects and ``claims``."""
    payload = {
        "sub": sub,
        "realm_access": {"roles": ["user", "admin"] if admin else ["user"]},
        "kaapana.ai/metadata": [f"read_{project}" for project in read] + [f"write_{project}" for project in write],
        **claims,
    }
    return jwt.encode(payload, None, algorithm="none")


def headers(token: str, project: str | None = None) -> dict[str, str]:
    sent = {"Authorization": f"Bearer {token}"}
    if project is not None:
        sent["Project"] = json.dumps({"id": project})
    return sent
