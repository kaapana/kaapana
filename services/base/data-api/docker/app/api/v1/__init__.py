import asyncio
import time
from typing import Any

from app.api.v1.endpoints import artifacts, entities, links, maintenance, metadata, queries
from app.auth import Access, authenticate, get_access, token_claims
from app.db.session import get_async_db
from app.services.event_bus import get_event_bus
from data_api_auth import Right
from fastapi import APIRouter, Depends, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocketDisconnect

# IANA's "Unauthorized". data-ui reconnects on any close, and the gateway gives the new handshake a fresh token.
TOKEN_EXPIRED = 3000

router = APIRouter()
authenticated = APIRouter(dependencies=[Depends(authenticate)])

authenticated.include_router(entities.router)
authenticated.include_router(links.router)
authenticated.include_router(metadata.router)
authenticated.include_router(artifacts.router)
authenticated.include_router(queries.router)
authenticated.include_router(maintenance.router)


@router.get("/health", summary="Health check")
async def health_check(
    db: AsyncSession = Depends(get_async_db),
) -> dict:  # noqa: ARG001
    return {"status": "ok"}


@authenticated.websocket("/ws/events")
async def events_websocket(
    websocket: WebSocket, access: Access = Depends(get_access), claims: dict[str, Any] = Depends(token_claims)
) -> None:
    """The events the token may read, until it expires."""
    bus = get_event_bus()
    # The scope is resolved before connect accepts, so a Project header the token lacks is refused with 403.
    await bus.connect(websocket, access.scope(Right.METADATA_READ))
    code = 1000
    try:
        async with asyncio.timeout(claims["exp"] - time.time()):
            while True:
                try:
                    await websocket.receive_text()
                except WebSocketDisconnect:
                    break
    except TimeoutError:
        code = TOKEN_EXPIRED
    finally:
        await bus.disconnect(websocket, code)


router.include_router(authenticated)
