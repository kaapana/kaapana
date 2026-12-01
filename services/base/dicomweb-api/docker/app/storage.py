"""Reading the DICOM series an entity holds from storage-api, as the caller: what this service needs of storage-api's
DICOM routes and no more.

Each request carries the caller's token as ``Authorization: Bearer`` and the ``Project`` header's project, which
storage-api verifies and decides on. A request without an answer, or answered with a 429 or a 5xx, is sent once
more, but not one answered with a 503 that says when to come back (Retry-After): the caller decides when.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from contextlib import asynccontextmanager
from typing import AsyncIterator, List, Optional

import httpx
from data_api import shared_http_client

from app.auth import Access
from app.config import get_settings
from app.upstream import _RETRIES, _shared

logger = logging.getLogger(__name__)

# The read timeout caps the silence between two chunks, not the transfer of a large series.
_TIMEOUT = httpx.Timeout(3600, connect=10, read=120)
_RESENT = frozenset({429, 500, 502, 503, 504})
# A slow request keeps running in storage-api, so a resend would pile on; the others fail alike every time.
_NOT_RESENT = (httpx.ReadTimeout, httpx.UnsupportedProtocol, httpx.LocalProtocolError)
_RESEND_AFTER = (1.0, 2.0)
"""The bounds, in seconds, of the random wait before a resend, so that callers that failed together do not resend
together."""


def _resent(response: httpx.Response) -> bool:
    return response.status_code in _RESENT and not (response.status_code == 503 and "retry-after" in response.headers)


async def _send(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    for attempt in range(_RETRIES + 1):
        try:
            response = await client.send(request, stream=True)
        except _NOT_RESENT:
            raise
        except httpx.TransportError as exc:
            if attempt == _RETRIES:
                raise
            reason = type(exc).__name__
        else:
            if attempt == _RETRIES or not _resent(response):
                return response
            await response.aclose()
            reason = response.status_code
        logger.warning("storage-api GET %s -> %s; sending it again", request.url, reason)
        await asyncio.sleep(random.uniform(*_RESEND_AFTER))


class StorageApi:
    """storage-api's DICOM reads of a series entity, as the caller of a request, on the client ``app.upstream``
    shares, or without one on a client of its own that leaving the context closes."""

    def __init__(self, access: Access) -> None:
        self._headers = {"Authorization": f"Bearer {access.token}"}
        if access.project is not None:
            self._headers["Project"] = json.dumps({"id": str(access.project)})
        shared = _shared()
        self._own = shared is None
        self._client = shared_http_client() if shared is None else shared

    async def __aenter__(self) -> StorageApi:
        return self

    async def __aexit__(self, *exc) -> None:
        if self._own:
            await self._client.aclose()

    @asynccontextmanager
    async def dicom_stream(
        self, entity_id: str, path: str = "", accept: Optional[str] = None, url_prefix: Optional[str] = None
    ) -> AsyncIterator[httpx.Response]:
        """storage-api's answer for ``path`` below the entity's DICOM root, "" for the whole series, its body unread
        and closed on leaving; ``accept`` is sent as Accept, none if None. Each URL in a DICOM JSON answer is
        relative to the entity's DICOM root or, given ``url_prefix``, a path or an http(s) URL ending in ``/``, put
        after it; storage-api answers 400 for another prefix. HTTPStatusError, its body read, for an answer that is no
        success."""
        url = f"{get_settings().storage_api_url}/v1/entities/{entity_id}/dicom" + (f"/{path}" if path else "")
        params = None if url_prefix is None else {"url_prefix": url_prefix}
        request = self._client.build_request("GET", url, params=params, headers=self._headers, timeout=_TIMEOUT)
        if accept is None:
            request.headers.pop("Accept", None)
        else:
            request.headers["Accept"] = accept
        response = await _send(self._client, request)
        try:
            if not response.is_success:
                await response.aread()
                response.raise_for_status()
            yield response
        finally:
            await response.aclose()

    async def dicom_instances(self, entity_id: str, url_prefix: str) -> List[dict]:
        """One DICOM JSON object per instance of the series, as a QIDO-RS search answers; ``url_prefix`` as for
        ``dicom_stream``."""
        async with self.dicom_stream(entity_id, "instances", url_prefix=url_prefix) as response:
            await response.aread()
            return response.json()
