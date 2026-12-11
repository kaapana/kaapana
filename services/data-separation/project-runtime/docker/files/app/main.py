import asyncio
import os
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from remote_compute_contract.archive import CHUNK_SIZE, UnsafeArchive, iter_tar_chunks, safe_extract
from task_api.processing_container.pc_models import ScaleRule, ScaleRuleMode
from task_api.processing_container.resources import max_file_size, sum_of_file_sizes

WORKFLOW_DATA_DIR = Path(os.getenv("WORKFLOW_DATA_DIR", "/kaapana/mounted/data"))
SUPPORTED_CLAIM_NAME = "workflow-data-pv-claim"
MAX_TRANSFER_BYTES = int(os.getenv("MAX_TRANSFER_BYTES", str(10 * 1024**3)))
UPLOAD_AREA = ".upload-tmp"


class FilesystemPathRequest(BaseModel):
    """A claim-scoped, sandboxed path into the mounted workflow-data PVC."""

    claim_name: str = Field(default=SUPPORTED_CLAIM_NAME)
    sub_path: str

    @field_validator("sub_path")
    @classmethod
    def validate_sub_path(cls, value: str) -> str:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("sub_path must be relative and must not contain '..'")
        return value


class MeasureRequest(FilesystemPathRequest):
    scale_rule: ScaleRule


class MeasureResponse(BaseModel):
    target_size: int


class DeleteResponse(BaseModel):
    # False if the path did not exist (idempotent no-op); True if it was removed.
    deleted: bool


class UsageResponse(BaseModel):
    exists: bool
    empty: bool
    size_bytes: int


class UploadResponse(BaseModel):
    files: int


app = FastAPI(title="Project Runtime", version="0.1.0")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/filesystem/measure", response_model=MeasureResponse)
def measure(request: MeasureRequest):
    _check_claim(request.claim_name)

    channel_path = _resolve_under_root(WORKFLOW_DATA_DIR, request.sub_path)
    target_path = _resolve_under_root(channel_path, request.scale_rule.target_dir or "")

    if not target_path.exists():
        return MeasureResponse(target_size=0)

    if request.scale_rule.mode == ScaleRuleMode.sum:
        target_size = sum_of_file_sizes(
            target_path=target_path,
            target_glob=request.scale_rule.target_glob or "*",
            target_regex=request.scale_rule.target_regex or ".*",
        )
    elif request.scale_rule.mode == ScaleRuleMode.max_file_size:
        target_size = max_file_size(
            target_path=target_path,
            target_glob=request.scale_rule.target_glob or "*",
            target_regex=request.scale_rule.target_regex or ".*",
        )
    elif request.scale_rule.mode == ScaleRuleMode.max_item_sum:
        item_paths = [path for path in channel_path.glob("*") if path.is_dir()]
        target_size = max(
            [
                sum_of_file_sizes(
                    target_path=_resolve_under_root(item_path, request.scale_rule.target_dir or ""),
                    target_glob=request.scale_rule.target_glob or "*",
                    target_regex=request.scale_rule.target_regex or ".*",
                )
                for item_path in item_paths
            ],
            default=0,
        )
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported scale_rule mode: {request.scale_rule.mode}",
        )

    return MeasureResponse(target_size=target_size)


@app.post("/filesystem/delete", response_model=DeleteResponse)
def delete(request: FilesystemPathRequest):
    """Recursively delete a sub-path of the workflow-data PVC.

    Idempotent: deleting a missing path is a no-op (deleted=False). Refuses to
    delete the volume root so a bug upstream can never wipe the whole PVC.
    """
    _check_claim(request.claim_name)

    target = _resolve_under_root(WORKFLOW_DATA_DIR, request.sub_path)
    if target == WORKFLOW_DATA_DIR.resolve():
        raise HTTPException(status_code=400, detail="Refusing to delete the volume root")

    if not target.exists():
        return DeleteResponse(deleted=False)

    shutil.rmtree(target)
    return DeleteResponse(deleted=True)


@app.post("/filesystem/usage", response_model=UsageResponse)
def usage(request: FilesystemPathRequest):
    """Report existence, emptiness and total file size of a PVC sub-path."""
    _check_claim(request.claim_name)

    target = _resolve_under_root(WORKFLOW_DATA_DIR, request.sub_path)
    if not target.exists():
        return UsageResponse(exists=False, empty=True, size_bytes=0)

    empty = target.is_dir() and not any(target.iterdir())
    total = 0
    for entry in target.rglob("*"):
        try:
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
        except (FileNotFoundError, PermissionError):
            continue
    return UsageResponse(exists=True, empty=empty, size_bytes=total)


@app.post("/filesystem/download")
def download(request: FilesystemPathRequest):
    """Stream a directory of the workflow-data PVC as tar archive.

    Symlinks and special files are refused, so the archive only contains data of the volume itself.
    """
    _check_claim(request.claim_name)

    source = _resolve_under_root(WORKFLOW_DATA_DIR, request.sub_path)
    if source == WORKFLOW_DATA_DIR.resolve():
        raise HTTPException(status_code=400, detail="Refusing to download the volume root")
    if not source.is_dir():
        raise HTTPException(status_code=404, detail="Directory does not exist")

    try:
        chunks = iter_tar_chunks(source)
    except UnsafeArchive as error:
        raise HTTPException(status_code=409, detail=str(error))
    return StreamingResponse(chunks, media_type="application/x-tar")


@app.put("/filesystem/upload", response_model=UploadResponse)
async def upload(request: Request, path_request: Annotated[FilesystemPathRequest, Query()]):
    """Unpack a tar archive into a directory of the workflow-data PVC and create the directory if needed.

    Files are merged into an existing directory. The archive is received and unpacked in a hidden directory of
    the volume first, so members with absolute paths, "..", links or device files, a damaged archive or a full
    disk leave the target untouched.
    """
    target, workdir = await asyncio.to_thread(_prepare_upload, path_request)
    try:
        archive = workdir / "upload.tar"
        await _receive(request, archive)
        files = await asyncio.to_thread(_unpack, archive, workdir / "files", target)
    except (UnsafeArchive, tarfile.TarError) as error:
        raise HTTPException(status_code=400, detail=str(error))
    except OSError as error:
        raise HTTPException(status_code=500, detail=f"Unpacking into {path_request.sub_path} failed: {error}")
    finally:
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
    return UploadResponse(files=files)


def _check_claim(claim_name: str) -> None:
    if claim_name != SUPPORTED_CLAIM_NAME:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported claim_name: {claim_name}",
        )


def _resolve_under_root(root: Path, relative_path: str) -> Path:
    root = root.resolve()
    path = (root / relative_path).resolve()
    if root != path and root not in path.parents:
        raise HTTPException(status_code=400, detail="Path escapes mounted volume")
    return path


def _prepare_upload(path_request: FilesystemPathRequest) -> tuple[Path, Path]:
    _check_claim(path_request.claim_name)

    root = WORKFLOW_DATA_DIR.resolve()
    upload_area = root / UPLOAD_AREA
    target = _resolve_under_root(root, path_request.sub_path)
    if target == root:
        raise HTTPException(status_code=400, detail="Refusing to unpack into the volume root")
    if target == upload_area or upload_area in target.parents:
        raise HTTPException(status_code=400, detail="Refusing to unpack into the upload area")
    if target.exists() and not target.is_dir():
        raise HTTPException(status_code=409, detail="Target exists and is not a directory")

    try:
        upload_area.mkdir(exist_ok=True)
        workdir = Path(tempfile.mkdtemp(dir=upload_area))
    except OSError as error:
        raise HTTPException(status_code=500, detail=f"Cannot prepare the upload: {error}")
    return target, workdir


async def _receive(request: Request, archive: Path) -> None:
    size = 0
    buffer = bytearray()
    with await asyncio.to_thread(open, archive, "wb") as out:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_TRANSFER_BYTES:
                raise HTTPException(status_code=413, detail=f"Upload exceeds {MAX_TRANSFER_BYTES} bytes")
            buffer += chunk
            if len(buffer) >= CHUNK_SIZE:
                await asyncio.to_thread(out.write, buffer)
                buffer.clear()
        await asyncio.to_thread(out.write, buffer)


def _unpack(archive: Path, staging: Path, target: Path) -> int:
    files = safe_extract(archive, staging, MAX_TRANSFER_BYTES)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, target)
        return len(files)

    entries = sorted(staging.rglob("*"))
    for path in entries:
        relative = path.relative_to(staging)
        destination = target / relative
        if destination.resolve() != destination:
            raise HTTPException(status_code=409, detail=f"Refusing to write through the symlink at {relative}")
        if destination.exists() and destination.is_dir() != path.is_dir():
            raise HTTPException(status_code=409, detail=f"{relative} already exists in the target as another type")
    for path in entries:
        destination = target / path.relative_to(staging)
        if path.is_dir():
            destination.mkdir(exist_ok=True)
        else:
            os.replace(path, destination)
    return len(files)
