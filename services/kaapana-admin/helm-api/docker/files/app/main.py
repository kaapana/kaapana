from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.v1.routers import applications, health, projects, releases
from app.errors import ServiceError
from app.logging_config import setup_logging

setup_logging()

DESCRIPTION = """\
The Helm API registers the helm-chart contents of installed extensions and deploys and undeploys
them as applications in a project. Each deployed application is one helm release, which this API
calls a release.

Errors have the body `{"detail": "<message>"}`. A request that is well-formed but rejected for its
content answers 400. Only a malformed request answers 422, and its `detail` is a list of validation
errors instead.

A route that answers 501 is part of the planned API and has no implementation yet.
"""

app = FastAPI(
    title="Kaapana Helm API",
    version="0.0.1",
    description=DESCRIPTION,
    docs_url="/docs",
    openapi_url="/openapi.json",
)

for router in (health.router, applications.router, releases.router, projects.router):
    app.include_router(router, prefix="/v1")


@app.exception_handler(ServiceError)
async def answer_service_error(request: Request, error: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=error.status_code, content={"detail": str(error)})
