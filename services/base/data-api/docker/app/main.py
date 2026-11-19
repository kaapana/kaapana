import asyncio
import contextlib
from collections.abc import AsyncIterator

from fastapi import FastAPI
from sqlalchemy.exc import DBAPIError

from .api.v1 import router as api_v1_router
from .api.v1.endpoints.helpers import nul_in_request_handler, unsafe_artifact_path_handler
from .db.session import engine
from .services.artifact_store import UnsafeArtifactPath
from .services.event_bus import get_event_bus


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    relay = asyncio.create_task(get_event_bus().run_relay(engine.url))
    yield
    relay.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await relay


def create_app() -> FastAPI:
    app = FastAPI(title="Data API", version="1.0.0", lifespan=lifespan)

    app.include_router(api_v1_router, prefix="/v1")
    app.add_exception_handler(DBAPIError, nul_in_request_handler)
    app.add_exception_handler(UnsafeArtifactPath, unsafe_artifact_path_handler)
    return app


app = create_app()
