import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.v1.routers import charts, health, releases
from app.api.v1.services.errors import (
    ConflictError,
    InvalidChartError,
    InvalidReleaseError,
    NotFoundError,
    ServiceError,
    StoredChartError,
    UpstreamError,
)
from app.database import UNREACHABLE_ERRORS
from app.helm import HelmError
from app.logging_config import setup_logging

setup_logging()
logger = logging.getLogger(__name__)

DESCRIPTION = """\
The Helm API registers helm charts and installs them as helm releases in a project.

A release is installed with `POST /v1/releases`, read with `GET /v1/releases` and uninstalled with
`DELETE /v1/releases/{release_id}`. Its status in the cluster is read with `GET /v1/releases/{release_id}/status`.
"""

app = FastAPI(
    title="Kaapana Helm API",
    version="0.0.1",
    description=DESCRIPTION,
    docs_url="/docs",
    openapi_url="/openapi.json",
)

app.include_router(health.router, prefix="/v1")
app.include_router(charts.router, prefix="/v1")
app.include_router(releases.router, prefix="/v1")

STATUS_CODES = {
    InvalidChartError: status.HTTP_400_BAD_REQUEST,
    InvalidReleaseError: status.HTTP_400_BAD_REQUEST,
    NotFoundError: status.HTTP_404_NOT_FOUND,
    ConflictError: status.HTTP_409_CONFLICT,
    StoredChartError: status.HTTP_500_INTERNAL_SERVER_ERROR,
    UpstreamError: status.HTTP_503_SERVICE_UNAVAILABLE,
}


def _log_failure(request: Request, error: Exception) -> None:
    logger.error("%s %s failed: %s", request.method, request.url.path, error)


@app.exception_handler(ServiceError)
async def answer_with_status_code(request: Request, error: ServiceError) -> JSONResponse:
    status_code = next(code for error_type, code in STATUS_CODES.items() if isinstance(error, error_type))
    # The other errors are mistakes of the caller. Their text often repeats values of the user, so it is not logged.
    if status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
        _log_failure(request, error)
    return JSONResponse(status_code=status_code, content={"detail": str(error)})


@app.exception_handler(HelmError)
async def helm_gave_no_answer(request: Request, error: HelmError) -> JSONResponse:
    """Answer 503, because the caller made no mistake and can send the request again."""
    _log_failure(request, error)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(error)})


async def database_gave_no_answer(request: Request, error: Exception) -> JSONResponse:
    logger.error("The database does not answer.", exc_info=error)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": "The database does not answer."}
    )


for error_type in UNREACHABLE_ERRORS:
    app.add_exception_handler(error_type, database_gave_no_answer)
