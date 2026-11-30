from app.api.v1.endpoints import artifacts, entities, links, maintenance, metadata, queries
from app.auth import authenticate
from app.db.session import get_async_db
from app.services.event_bus import get_event_bus
from fastapi import APIRouter, Depends, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.websockets import WebSocketDisconnect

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
async def events_websocket(websocket: WebSocket) -> None:
    bus = get_event_bus()
    await bus.connect(websocket)
    try:
        while True:
            try:
                await websocket.receive_text()
            except WebSocketDisconnect:
                break
    finally:
        await bus.disconnect(websocket)


router.include_router(authenticated)
