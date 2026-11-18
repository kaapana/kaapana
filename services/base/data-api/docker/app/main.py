from fastapi import FastAPI
from sqlalchemy.exc import DBAPIError

from .api.v1 import router as api_v1_router
from .api.v1.endpoints.helpers import nul_in_request_handler, unsafe_artifact_path_handler
from .services.artifact_store import UnsafeArtifactPath


def create_app() -> FastAPI:
    app = FastAPI(title="Data API", version="1.0.0")

    app.include_router(api_v1_router, prefix="/v1")
    app.add_exception_handler(DBAPIError, nul_in_request_handler)
    app.add_exception_handler(UnsafeArtifactPath, unsafe_artifact_path_handler)
    return app


app = create_app()
