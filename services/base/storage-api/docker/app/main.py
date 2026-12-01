import contextlib
from collections.abc import AsyncIterator

from fastapi import FastAPI

from app.api.v1 import router as api_v1_router
from app.services.backends import create_buckets, get_stores
from app.services.entities import shared_client


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # An invalid registry or a missing store credential stops the start instead of failing requests.
    create_buckets(get_stores())
    async with shared_client():
        yield


def create_app() -> FastAPI:
    app = FastAPI(title="Storage API", version="1.0.0", lifespan=lifespan)
    app.include_router(api_v1_router, prefix="/v1")
    return app


app = create_app()
