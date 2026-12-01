"""Calling data-api and storage-api as the caller, on one HTTP client per worker process, and passing their refusals
on."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator, Optional

import httpx
from data_api import DataClient, shared_http_client
from fastapi import FastAPI, HTTPException

from app.auth import Access
from app.config import get_settings

logger = logging.getLogger(__name__)

# A caller waits on the answer, so a failing service is resent once, not for the clients' default 45-90 s.
_RETRIES = 1

_http: Optional[httpx.AsyncClient] = None
"""The client every request's data-api and storage-api clients in this worker process send on, so that connections
are reused; open while ``lifespan`` runs."""
_unshared_warned = False


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global _http
    async with shared_http_client() as _http:
        yield
    _http = None


def _shared() -> Optional[httpx.AsyncClient]:
    """``_http``; None, with one warning per process, if ``lifespan`` did not run: each request then builds clients of
    its own."""
    global _unshared_warned
    if _http is None and not _unshared_warned:
        _unshared_warned = True
        logger.warning("No shared HTTP client, as the app's lifespan did not run: every request builds its own")
    return _http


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


def _data(access: Access) -> DataClient:
    return DataClient(
        get_settings().data_api_url, access.token, project=_project(access), retries=_RETRIES, http_client=_shared()
    )
