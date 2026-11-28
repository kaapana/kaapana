from __future__ import annotations

import itertools
import logging
from collections import defaultdict
from contextlib import contextmanager
from typing import Iterator, List, Literal, Optional, Tuple
from urllib.parse import quote
from uuid import UUID

import anyio.to_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.config import get_settings
from app.db.session import get_async_db
from app.models import DownloadRequest, Location, LocationFile, RecordedLocation, UploadDescriptor
from app.registry import render_prefix
from app.services.archive import stream_tar, stream_zip
from app.services.backends import Stores, get_stores
from app.services.backends.base import StorageBackend, StorageError
from app.services.entities import get_entity, home_project, home_projects, layout_values, upload_metadata_keys
from app.services.locations import add_location, get_location, list_locations
from app.services.upload import SLOT_WAIT_SECONDS, MultipartUpload, UploadsBusy

logger = logging.getLogger(__name__)

router = APIRouter()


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

    Member names come from stored object keys and PACS UIDs; whoever can upload or register a location
    chooses them, and the receiving side extracts the archive onto disk. Tar and zip cut a name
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


def _readable(entity_id: UUID, path: str) -> bool:
    try:
        _check_member_name(f"{entity_id}/{path}")
    except ValueError:
        return False
    return True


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


def _iter_files(
    plan: List[Tuple[UUID, List[Tuple[StorageBackend, BaseModel]]]],
) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
    """The members of each entity's locations in its top stores (see ``download``), newest location first; a name
    already taken is skipped."""
    for entity_id, locations in plan:
        top = max((backend.config.download_precedence for backend, _ in locations), default=0)
        names = set()
        for backend, locator in locations:
            if backend.config.download_precedence < top:
                continue
            for relpath, size, chunks in backend.fetch(locator):
                name = _check_member_name(f"{entity_id}/{relpath}")
                if name in names:
                    getattr(chunks, "close", lambda: None)()
                    continue
                names.add(name)
                yield name, size, chunks


@router.post("/download")
async def download(
    request: DownloadRequest,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    # Function scope: the session and its connection are released before the archive streams, not after it.
    session: AsyncSession = Depends(get_async_db, scope="function"),
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream the bytes of the entities as one archive of ``<entity_id>/<relpath>`` members.

    Of an entity's locations only those in its stores of the highest ``download_precedence`` are read: a file that
    only a lower store holds is left out, and a failing top store fails the download.
    """
    entity_ids = list(dict.fromkeys(request.entity_ids))
    # Only failures raised before answering can set the status (see ``_archive``): resolve every entity and its
    # locations up front.
    with _storage_errors():
        await home_projects(entity_ids, _resolve_token(x_forwarded_access_token, authorization))
    by_entity = defaultdict(list)
    for row in reversed(await list_locations(session, entity_ids)):
        backend = stores.backends.get(row.store_id)
        if backend is None:
            raise HTTPException(status_code=500, detail=f"Store '{row.store_id}' of a location is not configured")
        by_entity[row.entity_id].append((backend, backend.locator_model.model_validate(row.locator)))
    # A store call can take minutes; a connection held meanwhile is one the pool lacks.
    await session.close()

    files = _iter_files([(entity_id, by_entity[entity_id]) for entity_id in entity_ids])
    return await _archive(files, request.format, "download")


async def _archive(files: Iterator[Tuple[str, int, Iterator[bytes]]], format: str, name: str) -> StreamingResponse:
    """Stream ``files`` as the archive ``<name>.<format>``, its first member opened before answering.

    StreamingResponse sends 200 before pulling the body, so only failures raised before it can set the status.
    """
    with _storage_errors():
        first = await anyio.to_thread.run_sync(next, files, None)
    members = files if first is None else itertools.chain([first], files)
    # A client that leaves before the first byte leaves the archive unstarted, with the first member open.
    closables = (files,) if first is None else (first[2], files)
    stream, media_type = (stream_zip, "application/zip") if format == "zip" else (stream_tar, "application/x-tar")
    return _ClosingStreamingResponse(
        stream(members),
        closables,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={name}.{format}"},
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
                        "description": 'JSON UploadDescriptor, e.g. {"store":"minio","unit":"folder"}; '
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


@router.post("/entities/{entity_id}/upload", response_model=Location, openapi_extra={"requestBody": _UPLOAD_BODY})
async def upload(
    entity_id: UUID,
    request: Request,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> Location | Response:
    """Stream the multipart ``files`` parts into a store, an S3 store under the key its layout renders for the
    entity, a PACS store as the instances of one DICOM series; record and return the location written.

    The ``descriptor`` field must precede the files; the body is capped at ``MAX_UPLOAD_BYTES``.
    If the upload fails, the files stored so far remain; repeat the upload to complete it. The repeat overwrites
    the mutable ones; an immutable one counts as written if the repeat sends the same bytes, again immutable, and
    is refused with 409 otherwise. A PACS store takes unit ``folder`` only, no ``immutable``, and refuses with 422
    a file that is no DICOM instance or of another series than the first; the PACS keeps the instances sent before,
    and decides itself what a repeat that sends them again does (dcm4chee keeps the first). Only a few uploads
    write at once: one that gets no turn within a minute is answered 503 with ``Retry-After`` before any of its
    files is read.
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
            descriptor = UploadDescriptor.model_validate_json(body.descriptor)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid descriptor: {exc}")

        store_id = descriptor.store or stores.default_upload_store
        backend = stores.backends.get(store_id)
        if backend is None:
            raise HTTPException(status_code=400, detail=f"Unknown store '{store_id}'")
        store = backend.config
        if not store.accepts_uploads:
            raise HTTPException(status_code=400, detail=f"Store '{store_id}' is read-only")
        if descriptor.unit not in store.upload_units:
            raise HTTPException(
                status_code=400, detail=f"Store '{store_id}' takes no uploads of unit '{descriptor.unit}'"
            )
        if descriptor.immutable and store.immutability == "never":
            raise HTTPException(status_code=400, detail=f"Store '{store_id}' keeps no immutable objects")
        immutable = store.immutability == "always" or (store.immutability == "optional" and descriptor.immutable)

        with _storage_errors():
            token = _resolve_token(x_forwarded_access_token, authorization)
            entity = await get_entity(entity_id, token, upload_metadata_keys(store))
            if not store.serves(home_project(entity)):
                raise StorageError(403, f"Store '{store_id}' does not serve the entity's project")
            prefix = None if store.layout is None else render_prefix(store.layout, await layout_values(store, entity))
            locator = await body.stream_files(lambda files: backend.store(prefix, descriptor.unit, immutable, files))
    except UploadsBusy:
        raise HTTPException(
            status_code=503, detail="All upload slots are busy", headers={"Retry-After": str(SLOT_WAIT_SECONDS)}
        ) from None
    except ClientDisconnect:
        logger.info("Client disconnected during an upload; the store write was aborted")
        return Response(status_code=499)

    location = Location(store=store_id, locator=locator.model_dump())
    # The session's first use: it takes a database connection only once the bytes are written.
    await add_location(session, entity_id, location.store, location.locator)
    return location


@router.post("/entities/{entity_id}/locations", response_model=Location, tags=["admin"])
async def register_location(
    entity_id: UUID,
    location: Location,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> Location:
    """Record bytes that already lie in a store, for ingest and institutional data. Admin endpoint."""
    backend = stores.backends.get(location.store)
    if backend is None:
        raise HTTPException(status_code=400, detail=f"Unknown store '{location.store}'")
    try:
        locator = backend.locator_model.model_validate(location.locator)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid locator for store '{location.store}': {exc}")
    with _storage_errors():
        await get_entity(entity_id, _resolve_token(x_forwarded_access_token, authorization))
    location = Location(store=location.store, locator=locator.model_dump())
    await add_location(session, entity_id, location.store, location.locator)
    return location


@router.get("/entities/{entity_id}/locations", response_model=List[RecordedLocation])
async def get_locations(
    entity_id: UUID,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> List[RecordedLocation]:
    """The entity's locations in the order a download reads them: highest store ``download_precedence`` first, then
    newest first; a location in a store no longer in the registry comes last, without type and precedence."""
    with _storage_errors():
        await get_entity(entity_id, _resolve_token(x_forwarded_access_token, authorization))
    listed = []
    for row in reversed(await list_locations(session, [entity_id])):
        backend = stores.backends.get(row.store_id)
        store = None if backend is None else backend.config
        listed.append(
            RecordedLocation(
                id=row.id,
                store=row.store_id,
                locator=row.locator,
                type=None if store is None else store.type,
                download_precedence=None if store is None else store.download_precedence,
                created_at=row.created_at,
            )
        )
    return sorted(
        listed, key=lambda location: (location.download_precedence is None, -(location.download_precedence or 0))
    )


async def _location(
    session: AsyncSession, stores: Stores, entity_id: UUID, location_id: UUID, token: Optional[str]
) -> Tuple[StorageBackend, BaseModel]:
    """The backend and locator of the entity's location ``location_id``, the entity looked up as the caller."""
    with _storage_errors():
        await get_entity(entity_id, token)
    row = await get_location(session, entity_id, location_id)
    await session.close()  # as in ``download``
    if row is None:
        raise HTTPException(status_code=404, detail=f"Location {location_id} not found")
    backend = stores.backends.get(row.store_id)
    if backend is None:
        raise HTTPException(status_code=500, detail=f"Store '{row.store_id}' of a location is not configured")
    return backend, backend.locator_model.model_validate(row.locator)


@router.get("/entities/{entity_id}/locations/{location_id}/files", response_model=List[LocationFile])
async def get_location_files(
    entity_id: UUID,
    location_id: UUID,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> List[LocationFile]:
    """The files of the entity's location ``location_id``, by the paths ``download_location`` names its members;
    a PACS series lists its instances as ``<SOPInstanceUID>.dcm`` without a size."""
    token = _resolve_token(x_forwarded_access_token, authorization)
    backend, locator = await _location(session, stores, entity_id, location_id, token)
    with _storage_errors():
        files = await anyio.to_thread.run_sync(backend.list_files, locator)
    return [LocationFile(path=path, size=size, readable=_readable(entity_id, path)) for path, size in files]


@router.get("/entities/{entity_id}/locations/{location_id}/files/{path:path}")
async def download_location_file(
    entity_id: UUID,
    location_id: UUID,
    path: str,
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream the file at ``path`` of the entity's location ``location_id`` as an attachment; 400 for a path the
    archives refuse as well, which the listing marks unreadable.

    Whoever uploads chooses the bytes, so they are never served inline or sniffed as a type from the platform origin.
    """
    with _storage_errors():
        _check_member_name(f"{entity_id}/{path}")
    token = _resolve_token(x_forwarded_access_token, authorization)
    backend, locator = await _location(session, stores, entity_id, location_id, token)
    with _storage_errors():
        size, chunks = await anyio.to_thread.run_sync(backend.open_file, locator, path)
    # As Starlette's FileResponse builds it (RFC 6266): a plain name quoted, any other percent-encoded.
    name = path.rsplit("/", 1)[-1]
    encoded = quote(name, safe="")
    disposition = f'attachment; filename="{name}"' if encoded == name else f"attachment; filename*=utf-8''{encoded}"
    headers = {"Content-Disposition": disposition, "Content-Length": str(size), "X-Content-Type-Options": "nosniff"}
    return _ClosingStreamingResponse(chunks, (), media_type="application/octet-stream", headers=headers)


@router.get("/entities/{entity_id}/locations/{location_id}/download")
async def download_location(
    entity_id: UUID,
    location_id: UUID,
    format: Literal["tar", "zip"] = "zip",
    x_forwarded_access_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream the files of the entity's location ``location_id`` as one archive of ``<entity_id>/<relpath>`` members,
    whatever the precedence of its store. A GET, so that a link saves it straight to disk."""
    token = _resolve_token(x_forwarded_access_token, authorization)
    backend, locator = await _location(session, stores, entity_id, location_id, token)
    return await _archive(_iter_files([(entity_id, [(backend, locator)])]), format, str(entity_id))
