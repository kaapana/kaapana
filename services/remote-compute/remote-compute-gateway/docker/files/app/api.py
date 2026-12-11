import asyncio
import hashlib
import hmac
import shutil
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import ValidationError
from remote_compute_contract import (
    CHANNEL_NAME_PATTERN,
    CONTENT_SHA256_HEADER,
    IDEMPOTENCY_KEY_HEADER,
    TAR_CONTENT_TYPE,
    Capabilities,
    ErrorCode,
    JobCreated,
    JobSpec,
    JobStatus,
    LogChunk,
    Manifest,
    StagingCreated,
    UploadResult,
)

from app.service import Gateway, GatewayError


def get_gateway(request: Request) -> Gateway:
    return request.app.state.gateway


def require_token(request: Request, authorization: Optional[str] = Header(default=None)) -> None:
    expected = request.app.state.token
    presented = authorization[len("Bearer ") :] if authorization and authorization.startswith("Bearer ") else ""
    if not hmac.compare_digest(presented.encode(), expected.encode()):
        raise GatewayError(401, ErrorCode.UNAUTHORIZED, "missing or invalid token")


def validation_details(error) -> dict:
    return {"errors": [{"loc": list(e["loc"]), "msg": e["msg"]} for e in error.errors()]}


def _check_channel(channel: str) -> str:
    if not CHANNEL_NAME_PATTERN.fullmatch(channel):
        raise GatewayError(400, ErrorCode.VALIDATION_FAILED, f"invalid channel name {channel!r}")
    return channel


UPLOAD_WRITE_BYTES = 1024 * 1024

router = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])


@router.get("/capabilities", summary="Profiles, runtimes, staging modes and limits of this backend")
def get_capabilities(gateway: Gateway = Depends(get_gateway)) -> Capabilities:
    return gateway.capabilities()


@router.post("/staging", status_code=201, summary="Create an isolated staging area")
def create_staging(gateway: Gateway = Depends(get_gateway)) -> StagingCreated:
    return gateway.create_staging()


async def _receive(request: Request, archive: Path, limit: int) -> Tuple[str, int]:
    """
    Write the request body to archive and return its SHA-256 and size. Writing and hashing run in a thread, so a big
    upload doesn't stop the event loop from answering other requests.
    """
    digest = hashlib.sha256()
    size = 0
    buffer = bytearray()

    def write(out, data: bytearray) -> None:
        digest.update(data)
        out.write(data)

    with await asyncio.to_thread(open, archive, "wb") as out:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise GatewayError(413, ErrorCode.TOO_LARGE, f"upload exceeds {limit} bytes")
            buffer += chunk
            if len(buffer) >= UPLOAD_WRITE_BYTES:
                await asyncio.to_thread(write, out, buffer)
                buffer.clear()
        await asyncio.to_thread(write, out, buffer)
    return digest.hexdigest(), size


@router.put("/staging/{staging_id}/inputs/{channel}", summary="Upload an input channel as tar archive")
async def upload_input(
    staging_id: str,
    channel: str,
    request: Request,
    x_content_sha256: str = Header(alias=CONTENT_SHA256_HEADER),
    gateway: Gateway = Depends(get_gateway),
) -> UploadResult:
    _check_channel(channel)
    workdir = Path(await asyncio.to_thread(tempfile.mkdtemp, dir=gateway.config.data_dir))
    try:
        archive = workdir / "upload.tar"
        sha256, size = await _receive(request, archive, gateway.config.limits.max_input_bytes)
        if sha256 != x_content_sha256:
            raise GatewayError(422, ErrorCode.CHECKSUM_MISMATCH, f"checksum of input channel {channel} doesn't match")
        return await run_in_threadpool(gateway.upload_input, staging_id, channel, archive, sha256, size)
    finally:
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)


@router.delete("/staging/{staging_id}", status_code=204, summary="Delete a staging area")
def delete_staging(staging_id: str, gateway: Gateway = Depends(get_gateway)) -> Response:
    gateway.delete_staging(staging_id)
    return Response(status_code=204)


@router.post("/jobs", summary="Submit a job, at most once per Idempotency-Key")
async def submit_job(
    request: Request,
    response: Response,
    idempotency_key: str = Header(alias=IDEMPOTENCY_KEY_HEADER, min_length=1, max_length=512),
    gateway: Gateway = Depends(get_gateway),
) -> JobCreated:
    try:
        spec = JobSpec.model_validate_json(await request.body())
    except ValidationError as error:
        raise GatewayError(
            400, ErrorCode.VALIDATION_FAILED, "invalid job specification", validation_details(error)
        ) from error
    created, is_new = await run_in_threadpool(gateway.submit, idempotency_key, spec)
    response.status_code = 201 if is_new else 200
    return created


@router.get("/jobs/{job_id}", summary="Normalized job status")
def get_job(job_id: str, gateway: Gateway = Depends(get_gateway)) -> JobStatus:
    return gateway.status(job_id)


@router.get("/jobs/{job_id}/logs", summary="Next chunk of the job log")
def get_logs(
    job_id: str,
    cursor: Optional[str] = Query(default=None),
    max_bytes: int = Query(default=256 * 1024, ge=1),
    gateway: Gateway = Depends(get_gateway),
) -> LogChunk:
    return gateway.logs(job_id, cursor, max_bytes)


@router.delete("/jobs/{job_id}", status_code=202, summary="Cancel a job")
def cancel_job(job_id: str, response: Response, gateway: Gateway = Depends(get_gateway)) -> JobStatus:
    if gateway.status(job_id).state.is_terminal:
        response.status_code = 200
    return gateway.cancel(job_id)


@router.get("/jobs/{job_id}/manifest", summary="Result manifest of a finished job")
def get_manifest(job_id: str, gateway: Gateway = Depends(get_gateway)) -> Manifest:
    return gateway.manifest(job_id)


@router.get("/jobs/{job_id}/outputs/{channel}", summary="Output channel of a succeeded job as tar archive")
def get_output(job_id: str, channel: str, gateway: Gateway = Depends(get_gateway)) -> FileResponse:
    _check_channel(channel)
    path, sha256 = gateway.output_archive(job_id, channel)
    return FileResponse(path, media_type=TAR_CONTENT_TYPE, headers={CONTENT_SHA256_HEADER: sha256})
