from fastapi import FastAPI

from app.api.v1.routers import health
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
