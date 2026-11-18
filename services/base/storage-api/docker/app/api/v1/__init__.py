from __future__ import annotations

import itertools
import json
import logging
from contextlib import contextmanager
from typing import Iterator, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import TypeAdapter, ValidationError
from starlette.requests import ClientDisconnect

from app.config import get_settings
from app.models import DownloadItem, DownloadRequest, UploadResponse, UploadTarget
from app.services.archive import stream_tar, stream_zip
from app.services.backends import get_backend
from app.services.backends.base import StorageError
from app.services.upload import SLOT_WAIT_SECONDS, MultipartUpload, UploadsBusy

logger = logging.getLogger(__name__)

router = APIRouter()

_upload_target_adapter: TypeAdapter = TypeAdapter(UploadTarget)


def _resolve_token(x_forwarded_access_token: Optional[str], authorization: Optional[str]) -> Optional[str]:
    """Prefer the forwarded token, else the bearer in Authorization."""
    if x_forwarded_access_token:
        return x_forwarded_access_token
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[len("bearer ") :].strip()
    return None


@contextmanager
def _storage_errors() -> Iterator[None]:
    """Map a ValueError to 400 and a StorageError to its own status instead of a 500."""
    try:
        yield
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except StorageError as exc:
        if exc.status_code >= 500:
            logger.warning("Store request failed: %s", exc.detail, exc_info=exc)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


def _check_member_name(name: str) -> str:
    """Raise ValueError unless ``name`` is a relative path without a NUL or empty, ``.`` or ``..`` segments.

    Member names come from the caller's item id, stored object keys and PACS UIDs; whoever can write a
    coordinate chooses them, and the receiving side extracts the archive onto disk. Tar and zip cut a name
    at its first NUL, which would hide a ``..`` segment from the split below. Windows extractors also split
    at backslashes and read a leading backslash or drive (``\\x``, ``C:x``) as absolute, so those are refused
    and ``..`` counts between backslashes; other backslashes and colons are legal in object keys and stay.
    """
    if (
        "\x00" in name
        or name.startswith("\\")
        or (name[1:2] == ":" and name[:1].isascii() and name[:1].isalpha())
        or any(part in ("", ".") for part in name.split("/"))
        or ".." in name.replace("\\", "/").split("/")
    ):
        raise ValueError(f"Unsafe archive member name {name!r}")
    return name


class _ClosingStreamingResponse(StreamingResponse):
    """Close the archive and ``closables`` when the response ends, also when the client leaves early.

    Starlette only drops the iterator then, and a reference cycle keeps it, with the store connection it holds
    open, alive until the next garbage collection, which an idle worker may not run for minutes.
    """

    def __init__(self, content: Iterator[bytes], closables: tuple, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._closables = (content, *closables)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # No worker thread is inside them any more: Starlette waits for the one pulling the archive.
            for closable in self._closables:
                getattr(closable, "close", lambda: None)()
            # A finished GET still holds the client's connection pool; this response may outlive the request.
            self._closables = ()


def _iter_files(items: list[DownloadItem], access_token: Optional[str]) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
    for item in items:
        for coordinate in item.coordinates:
            backend = get_backend(coordinate.type)
            for relpath, size, chunks in backend.fetch(coordinate, access_token):
                yield _check_member_name(f"{item.id}/{relpath}"), size, chunks


@router.post("/download")
def download(
    request: DownloadRequest,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> StreamingResponse:
    # StreamingResponse sends 200 before pulling the body, so only failures raised here can set the status:
    # validate every item id and coordinate type up front and pull the first member before answering.
    for item in request.items:
        with _storage_errors():
            _check_member_name(item.id)
        for coordinate in item.coordinates:
            if get_backend(coordinate.type) is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"No storage backend for coordinate type '{coordinate.type}'",
                )

    token = _resolve_token(x_forwarded_access_token, authorization)

    files = _iter_files(request.items, token)
    with _storage_errors():
        first = next(files, None)
    members = files if first is None else itertools.chain([first], files)
    # A client that leaves before the first byte leaves the archive unstarted, with the first member open.
    closables = (files,) if first is None else (first[2], files)
    if request.format == "zip":
        return _ClosingStreamingResponse(
            stream_zip(members),
            closables,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename=download.zip"},
        )
    return _ClosingStreamingResponse(
        stream_tar(members),
        closables,
        media_type="application/x-tar",
        headers={"Content-Disposition": "attachment; filename=download.tar"},
    )


# The endpoint parses the raw body itself, so the multipart contract is declared here for the API docs.
_UPLOAD_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["descriptor", "files"],
                "properties": {
                    "descriptor": {
                        "type": "string",
                        "description": 'JSON UploadTarget, e.g. {"store":"s3","bucket":"b","key_prefix":"p/"}; '
                        "must precede the files",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                        "description": "One part per file, named by its path relative to the uploaded folder",
                    },
                },
            }
        }
    },
}


@router.post("/upload", response_model=UploadResponse, openapi_extra={"requestBody": _UPLOAD_BODY})
async def upload(
    request: Request,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> UploadResponse | Response:
    """Stream the multipart ``files`` parts into the target store while they arrive; return their coordinates.

    The ``descriptor`` field must precede the files; the body is capped at ``MAX_UPLOAD_BYTES``.
    If the upload fails, the files stored so far remain; repeat the upload to the same prefix to complete
    or overwrite them. Only a few uploads write at once: one that gets no turn within a minute is answered
    503 with ``Retry-After`` before any of its files is read.

    The mirror image of ``/download``: the storage-api moves bytes only; the
    caller records the returned coordinates on a new Data API entity. Bytes are
    written first, so a later failure to create the entity merely orphans an
    object rather than leaving a dangling coordinate.
    """
    try:
        with _storage_errors():
            body = MultipartUpload(request, get_settings().max_upload_bytes)
            has_files = await body.read_fields()
        if body.descriptor is None:
            raise HTTPException(status_code=422, detail="The descriptor field must come before the files")
        if not has_files:
            raise HTTPException(status_code=422, detail="No files to upload")
        try:
            target = _upload_target_adapter.validate_python(json.loads(body.descriptor))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid descriptor: {exc}")

        backend = get_backend(target.store)
        if backend is None:
            raise HTTPException(
                status_code=400,
                detail=f"No storage backend for store '{target.store}'",
            )

        token = _resolve_token(x_forwarded_access_token, authorization)
        with _storage_errors():
            coordinates = await body.stream_files(lambda files: backend.store(target, files, token))
    except UploadsBusy:
        raise HTTPException(
            status_code=503, detail="All upload slots are busy", headers={"Retry-After": str(SLOT_WAIT_SECONDS)}
        ) from None
    except ClientDisconnect:
        logger.info("Client disconnected during an upload; the store write was aborted")
        return Response(status_code=499)

    return UploadResponse(coordinates=coordinates)
