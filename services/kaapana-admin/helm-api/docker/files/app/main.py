from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.v1.routers import charts, health
from app.api.v1.services.errors import ConflictError, InvalidChartError, NotFoundError, ServiceError
from app.logging_config import setup_logging

setup_logging()

DESCRIPTION = """\
The Helm API registers helm charts and installs them as helm releases in a project.

The service has no routes for releases yet.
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

STATUS_CODES = {
    InvalidChartError: status.HTTP_400_BAD_REQUEST,
    NotFoundError: status.HTTP_404_NOT_FOUND,
    ConflictError: status.HTTP_409_CONFLICT,
}


@app.exception_handler(ServiceError)
async def handle_service_error(request: Request, error: ServiceError) -> JSONResponse:
    status_code = next(code for error_type, code in STATUS_CODES.items() if isinstance(error, error_type))
    return JSONResponse(status_code=status_code, content={"detail": str(error)})
