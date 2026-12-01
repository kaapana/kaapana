"""Shared HTTP helpers for the Data API clients.

Keeps the clients kaapanapy-free: default service URLs are derived from plain
environment variables, and retry/backoff is implemented here (urllib3's ``Retry``
is requests-only and has no httpx equivalent).
"""

import asyncio
import json
import logging
import os
import random
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import AsyncIterator, Callable, Optional, Union

import httpx

logger = logging.getLogger(__name__)

# Status codes worth retrying (rate limiting + transient server errors).
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

# 45-90 s of waiting in total: rides out a Recreate restart of data-api or storage-api.
RETRIES = 6
BACKOFF_FACTOR = 2.0
_MAX_DELAY = 30.0

# httpcore raises these only while connecting or waiting for a pooled connection, before a byte is sent.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

_HTTPX_HEADERS = frozenset(("accept", "accept-encoding", "connection", "user-agent"))  # what every httpx client sends


def resendable(response: httpx.Response) -> bool:
    """Whether an answer is worth resending: a 429 or 5xx, but not a 503 that says when to come back (Retry-After).
    A resend sooner would ignore it and waiting it out would hold an interactive caller as long, so the caller
    decides."""
    return response.status_code in _RETRY_STATUS and not (
        response.status_code == 503 and "retry-after" in response.headers
    )


def backoff_delay(attempt: int, factor: float) -> float:
    """Capped exponential delay, randomised so clients that failed together do not retry in lockstep."""
    delay = min(_MAX_DELAY, factor * 2**attempt)
    return random.uniform(delay / 2, delay)


def services_namespace() -> str:
    """Resolve the in-cluster services namespace from the environment."""
    return os.environ.get("KAAPANA_SERVICES_NAMESPACE") or os.environ.get("SERVICES_NAMESPACE") or "services"


def default_data_api_url() -> str:
    """Default Data API base URL (in-cluster service DNS, no ingress prefix)."""
    explicit = os.environ.get("KAAPANA_DATA_API_URL")
    if explicit:
        return explicit
    return f"http://data-api.{services_namespace()}.svc/v1"


def default_storage_api_url() -> str:
    """Default Storage API base URL (service root; ``/v1/...`` appended by callers)."""
    explicit = os.environ.get("KAAPANA_STORAGE_API_URL")
    if explicit:
        return explicit
    return f"http://storage-api.{services_namespace()}.svc"


class _TokenAuth(httpx.Auth):
    def __init__(self, token: Callable[[], str]):
        self._token = token

    def auth_flow(self, request: httpx.Request):
        token = self._token()
        request.headers["Authorization"] = f"Bearer {token}"
        request.headers["x-forwarded-access-token"] = token
        yield request


def token_auth(access_token: Union[str, Callable[[], str], None]) -> Optional[httpx.Auth]:
    """Send the token as ``Authorization: Bearer`` and ``x-forwarded-access-token``.

    A callable is asked before every request, retries included, so a run outlives one token; it is called
    synchronously and should cache, as kaapanapy's ``get_project_user_access_token`` does.
    """
    if not access_token:
        return None
    return _TokenAuth(access_token if callable(access_token) else lambda: access_token)


def project_headers(project: Optional[str]) -> dict:
    """The ``Project`` header, in the gateway's format, that narrows every request to one project."""
    return {"Project": json.dumps({"id": project})} if project else {}


def shared_http_client(transport: Optional[httpx.AsyncBaseTransport] = None) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for an application to open once per process and give every library client as its
    ``http_client``, so that connections are reused across requests and callers.

    It keeps no cookies, as one set in an answer to one caller would go with every caller's requests, and follows no
    redirect. The number of connections is not capped: a streamed answer holds its connection while its reader reads,
    and a cap would let a few slow readers make every other caller wait. Idle connections close after 4 s, before
    uvicorn's 5 s keep-alive ends them on the server, so that none is reused as it closes.
    """
    return httpx.AsyncClient(
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=100, keepalive_expiry=4),
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        follow_redirects=False,
        transport=transport,
    )


class SharedClient:
    """An ``httpx.AsyncClient`` the application owns and shares between callers, as one library client sends on it.

    The token, the ``Project`` header and the timeout go with each request instead of being the client's defaults, so
    that nothing of one caller stays on it; closing leaves it open for its owner. ValueError for a client that carries
    auth, cookies or default headers of its own; see ``shared_http_client``.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        access_token: Union[str, Callable[[], str], None],
        project: Optional[str],
        timeout: Union[float, httpx.Timeout],
    ):
        if client.auth is not None or client.cookies or set(client.headers) - _HTTPX_HEADERS:
            raise ValueError("A shared client must carry no auth, cookies or default headers of its own")
        self._client = client
        self._auth = token_auth(access_token)
        self._headers = project_headers(project)
        self.timeout = httpx.Timeout(timeout)

    def build_request(self, method: str, url: str, **kwargs) -> httpx.Request:
        kwargs.setdefault("timeout", self.timeout)
        return self._client.build_request(method, url, headers=self._headers, **kwargs)

    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        # A redirect would carry x-forwarded-access-token to wherever it leads.
        return await self._client.send(request, auth=self._auth, follow_redirects=False, **kwargs)

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        return await self.send(self.build_request(method, url, **kwargs))

    async def post(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs) -> AsyncIterator[httpx.Response]:
        response = await self.send(self.build_request(method, url, **kwargs), stream=True)
        try:
            yield response
        finally:
            await response.aclose()

    async def aclose(self) -> None:
        pass


async def request_with_retries(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    retries: int = RETRIES,
    backoff_factor: float = BACKOFF_FACTOR,
    idempotent: bool = True,
    **kwargs,
) -> httpx.Response:
    """Issue a request, retrying transport errors and ``resendable`` answers with jittered exponential backoff.

    Only safe for idempotent/replayable payloads (JSON bodies) — do NOT use for
    streamed file uploads, whose body would be consumed on the first attempt.
    With ``idempotent=False`` a transport error is retried only if the request
    never left the client. A read timeout, a bad URL scheme or an illegal header
    is never retried. The last transport error is re-raised unchanged.
    """
    retryable = httpx.TransportError if idempotent else _NOT_SENT
    response: Optional[httpx.Response] = None
    for attempt in range(retries + 1):
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.ReadTimeout:
            # Usually a slow handler, not a dead peer; it keeps running server-side, so a resend piles on.
            raise
        except (httpx.UnsupportedProtocol, httpx.LocalProtocolError):
            # A bad URL or header is refused before sending, the same way on every attempt.
            raise
        except retryable as exc:
            if attempt == retries:
                raise
            reason = type(exc).__name__
        else:
            if not resendable(response) or attempt == retries:
                return response
            reason = response.status_code
        delay = backoff_delay(attempt, backoff_factor)
        logger.warning(
            "Data API %s %s -> %s; retry %d/%d in %.1fs",
            method,
            url,
            reason,
            attempt + 1,
            retries,
            delay,
        )
        await asyncio.sleep(delay)
    return response  # pragma: no cover - loop always returns
