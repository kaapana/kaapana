import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from remote_compute_contract import ErrorCode, ErrorDetail, ErrorResponse

from app.api import router, validation_details
from app.config import GatewayConfig, get_settings, load_gateway_config
from app.providers import SchedulerProvider, build_provider
from app.service import Gateway, GatewayError

logging.basicConfig(level=get_settings().LOG_LEVEL.upper())

HOUSEKEEPING_INTERVAL_S = 60
FINALIZE_INTERVAL_S = 5


def _error_response(status_code: int, code: ErrorCode, message: str, details: Optional[dict] = None) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message, details=details or {}))
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


async def refresh_periodically(gateway: Gateway) -> None:
    while True:
        await asyncio.sleep(max(gateway.config.status_interval_s, 1))
        try:
            await asyncio.to_thread(gateway.refresh_if_due)
        except Exception:
            logging.exception("Checking the jobs failed")


async def finalize_periodically(gateway: Gateway) -> None:
    while True:
        await asyncio.sleep(FINALIZE_INTERVAL_S)
        try:
            await asyncio.to_thread(gateway.finalize_pending)
        except Exception:
            logging.exception("Fetching the outputs of finished jobs failed")


async def housekeeping_periodically(gateway: Gateway) -> None:
    while True:
        await asyncio.sleep(HOUSEKEEPING_INTERVAL_S)
        try:
            await asyncio.to_thread(gateway.housekeeping)
        except Exception:
            logging.exception("Gateway housekeeping failed")


def create_app(config: Optional[GatewayConfig] = None, provider: Optional[SchedulerProvider] = None) -> FastAPI:
    config = config or load_gateway_config(Path(get_settings().GATEWAY_CONFIG))
    provider = provider or build_provider(config.provider)

    gateway = Gateway(config, provider)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = [
            asyncio.create_task(housekeeping_periodically(gateway)),
            asyncio.create_task(refresh_periodically(gateway)),
            asyncio.create_task(finalize_periodically(gateway)),
        ]
        yield
        for task in tasks:
            task.cancel()

    app = FastAPI(title="Remote Compute Gateway", version="0.0.1", lifespan=lifespan)
    app.state.gateway = gateway
    app.state.token = config.token_file.read_text().strip()
    if not app.state.token:
        raise ValueError(f"token file {config.token_file} is empty")

    app.include_router(router)

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, error: GatewayError) -> JSONResponse:
        return _error_response(error.status_code, error.code, error.message, error.details)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        return _error_response(400, ErrorCode.VALIDATION_FAILED, "invalid request", validation_details(error))

    @app.get("/health", summary="Health check")
    def health_check() -> dict:
        return {"status": "ok", "provider": "reachable" if gateway.provider_healthy() else "unreachable"}

    return app
