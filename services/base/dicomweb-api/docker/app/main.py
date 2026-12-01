from fastapi import FastAPI

app = FastAPI(title="DICOMweb API", version="1.0.0")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
