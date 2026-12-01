"""Calling data-api and storage-api as the caller, and passing their refusals on."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

import httpx
from fastapi import HTTPException

from app.auth import Access

# A caller waits on the answer, so a failing service is resent once, not for the clients' default 45-90 s.
_RETRIES = 1


def _detail(service: str, response: httpx.Response) -> str:
    """The ``detail`` of ``service``'s answer if it is a text, else a fixed one."""
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = None
    return detail if isinstance(detail, str) else f"{service} answered {response.status_code}"


@contextmanager
def _upstream(service: str) -> Iterator[None]:
    """Pass a refusal of ``service`` (a 4xx or 501) on with its status, detail and WWW-Authenticate, which tells a
    caller whose token it refused how to authenticate; any other failure, no answer, or an answer that is not what
    ``service`` promises (ValueError) is a 502."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status < 500 or status == 501:
            challenge = exc.response.headers.get("www-authenticate")
            headers = None if challenge is None else {"WWW-Authenticate": challenge}
            raise HTTPException(status_code=status, detail=_detail(service, exc.response), headers=headers) from exc
        raise HTTPException(status_code=502, detail=f"{service} answered {status}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"{service} unreachable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"Unusable answer of {service}: {exc}") from exc


def _project(access: Access) -> Optional[str]:
    return None if access.project is None else str(access.project)
