from fastapi import FastAPI

from app.search import router as search_router
from app.series import router as series_router
from app.upstream import lifespan

# The redirect's URL would drop the gateway prefix, and with it a request's project scope.
app = FastAPI(title="DICOMweb API", version="1.0.0", redirect_slashes=False, lifespan=lifespan)
app.include_router(series_router)
app.include_router(search_router)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
