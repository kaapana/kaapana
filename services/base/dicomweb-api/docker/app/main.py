from fastapi import FastAPI

from app.series import router as series_router

# The redirect's URL would drop the gateway prefix, and with it a request's project scope.
app = FastAPI(title="DICOMweb API", version="1.0.0", redirect_slashes=False)
app.include_router(series_router)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
