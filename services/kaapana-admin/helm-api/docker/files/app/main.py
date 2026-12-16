from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.v1.routers import health
from app.helm import HelmError
from app.logging_config import setup_logging

setup_logging()

DESCRIPTION = """\
The Helm API registers helm charts and installs them as helm releases in a project.

The service has no routes for charts and releases yet.
"""

app = FastAPI(
    title="Kaapana Helm API",
    version="0.0.1",
    description=DESCRIPTION,
    docs_url="/docs",
    openapi_url="/openapi.json",
)

app.include_router(health.router, prefix="/v1")


@app.exception_handler(HelmError)
async def helm_gave_no_answer(request: Request, error: HelmError) -> JSONResponse:
    """Answer 503, because the caller made no mistake and can send the request again."""
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(error)})
