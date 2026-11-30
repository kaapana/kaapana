"""A running server refuses requests and WebSocket handshakes without a valid token, and closes a WebSocket when
its token expires."""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest
import tokens
import websockets

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live auth tests")


def _events_url() -> str:
    return LIVE_URL.replace("http://", "ws://", 1) + "/ws/events"


async def test_http_without_a_token_is_401_and_health_is_open() -> None:
    async with httpx.AsyncClient(base_url=LIVE_URL, trust_env=False) as client:
        assert (await client.get("/entities")).status_code == 401
        assert (await client.get("/health")).status_code == 200


async def test_the_websocket_handshake_without_a_token_is_401() -> None:
    with pytest.raises(websockets.InvalidStatus) as refused:
        async with websockets.connect(_events_url(), proxy=None, open_timeout=10):
            pass
    assert refused.value.response.status_code == 401


async def test_the_websocket_handshake_with_a_token_opens() -> None:
    async with websockets.connect(
        _events_url(), proxy=None, open_timeout=10, additional_headers=tokens.admin_headers()
    ):
        pass


async def test_the_websocket_closes_with_3000_when_its_token_expires() -> None:
    expires = int(time.time()) + 2
    async with websockets.connect(
        _events_url(), proxy=None, open_timeout=10, additional_headers=tokens.headers(tokens.token(exp=expires))
    ) as ws:
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await asyncio.wait_for(ws.recv(), 10)
    assert closed.value.rcvd.code == 3000 and time.time() >= expires - 0.1
