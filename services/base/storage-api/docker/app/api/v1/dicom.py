from __future__ import annotations

import re
from typing import Optional, Tuple
from uuid import UUID

import anyio.to_thread
from data_api_auth import Right
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.helpers import _ClosingStreamingResponse, _locations_newest_first, _storage_errors
from app.auth import Access, authenticate, get_access
from app.db.session import get_async_db
from app.models import BULKDATA_PATH_PATTERN, FRAMES_PATTERN, SOP_UID_PATTERN
from app.services.backends import Stores, get_stores
from app.services.backends.base import DicomReader, RangedFiles, StorageBackend
from app.services.entities import get_entity, home_project
from app.services.file_dicom_reader import FileDicomReader

router = APIRouter(tags=["dicom"], dependencies=[Depends(authenticate)])


_SOP_UID = re.compile(SOP_UID_PATTERN)
_FRAMES = re.compile(FRAMES_PATTERN)
_BULKDATA_PATH = re.compile(BULKDATA_PATH_PATTERN)
# What another service asks the URLs of its caller's answer to start with: a path, a single "/" first, or an http(s)
# URL with a port up to 65535, ending in "/", without "." or ".." segments, of characters that no JSON string escapes
# and no URL encodes.
_URL_PREFIX = re.compile(
    r"^(?=.{1,1024}$)(https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)"
    r"(:(6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5]?[0-9]{1,4}))?)?"
    r"/((?!\.{1,2}/)[A-Za-z0-9._~-]+/)*$"
)
_DICOM_JSON = "application/dicom+json"
# As for ``download_location_file``; the PACS may also answer in any media type the forwarded Accept asks for.
_UNTRUSTED = {"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"}


def _check(pattern: re.Pattern, value: str, name: str) -> None:
    """400 unless ``value`` matches ``pattern``, before anything is looked up: it goes into a store URL."""
    if not pattern.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")


def _reader(backend: StorageBackend) -> Optional[DicomReader]:
    """The DICOM reads of ``backend``'s locations: its own, or the file reader's over the files of its folders; None
    if it has neither."""
    if isinstance(backend, DicomReader):
        return backend
    return FileDicomReader(backend) if isinstance(backend, RangedFiles) else None


async def _dicom_location(
    session: AsyncSession, stores: Stores, entity_id: UUID, access: Access, sop_uid: Optional[str] = None
) -> Tuple[DicomReader, object]:
    """The reader of the entity's first location in download order (highest store ``download_precedence``, then
    newest) that holds a DICOM series, and the series or, given ``sop_uid``, that instance of it as the reader finds
    them, once the caller may read the entity's bytes; 501 if no location's store type has DICOM reads, else 404 if
    none holds a series, as for an entity without one, or if the first that does lacks the instance."""
    with _storage_errors():
        entity = await get_entity(entity_id, access)
    access.require(Right.DATA_READ, entity_id, home_project(entity))
    located = (await _locations_newest_first(session, stores, [entity_id]))[entity_id]
    await session.close()  # as in ``download``
    if not located:
        raise HTTPException(status_code=404, detail=f"Entity {entity_id} has no location")
    in_order = sorted(located, key=lambda location: -location[0].config.download_precedence)  # stable: newest first
    readable = [(reader, locator) for backend, locator in in_order if (reader := _reader(backend)) is not None]
    if not readable:
        store_type = located[0][0].config.type
        raise HTTPException(
            status_code=501, detail=f"DICOM reads from a store of type '{store_type}' are not supported yet"
        )
    with _storage_errors():
        for reader, locator in readable:
            if sop_uid is None:
                found = await anyio.to_thread.run_sync(reader.series, locator)
            else:
                found = await anyio.to_thread.run_sync(reader.instance, locator, sop_uid)
            if found is not None:
                return reader, found
    raise HTTPException(status_code=404, detail=f"Entity {entity_id} holds no DICOM series")


def _dicom_json(read, *args) -> Response:
    """The datasets ``read(*args)`` gives encoded, as one DICOM JSON array, made in the worker thread that reads them;
    each is dropped once it is copied in, so that series metadata is held about once."""
    datasets = read(*args)
    body = bytearray(b"[")
    for n, dataset in enumerate(datasets):
        body += b"," if n else b""
        body += dataset
        datasets[n] = None
    body += b"]"
    return Response(memoryview(body), media_type=_DICOM_JSON)


async def _dicom_retrieve(
    session: AsyncSession, stores: Stores, entity_id: UUID, access: Access, retrieve, sop_uid: Optional[str] = None
) -> StreamingResponse:
    """Stream what ``retrieve(backend, found)`` opens in the store, in the media type the store gives it: ``found``
    is the series or, given ``sop_uid``, that instance, as ``_dicom_location`` finds them."""
    backend, found = await _dicom_location(session, stores, entity_id, access, sop_uid)
    with _storage_errors():
        content_type, chunks = await anyio.to_thread.run_sync(retrieve, backend, found)
    return _ClosingStreamingResponse(chunks, (), media_type=content_type, headers=_UNTRUSTED)


def _prefix(url_prefix: Optional[str]) -> str:
    """What every URL of a DICOM JSON answer starts with: ``url_prefix``, once it is checked, else nothing."""
    if url_prefix is None:
        return ""
    _check(_URL_PREFIX, url_prefix, "URL prefix")
    return url_prefix


@router.get("/entities/{entity_id}/dicom/instances")
async def search_dicom_instances(
    entity_id: UUID,
    url_prefix: Optional[str] = None,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> Response:
    """The instances of the entity's DICOM series as a QIDO-RS instance search answers them, with URLs relative to
    the entity's DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL,
    each after ``url_prefix`` if given: a path or an http(s) URL ending in ``/``, 400 for another."""
    prefix = _prefix(url_prefix)
    backend, series = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        return await anyio.to_thread.run_sync(_dicom_json, backend.search_instances, series, prefix)


@router.get("/entities/{entity_id}/dicom/metadata")
async def retrieve_dicom_metadata(
    entity_id: UUID,
    url_prefix: Optional[str] = None,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> Response:
    """The header of each instance of the entity's DICOM series (WADO-RS metadata), with URLs relative to the
    entity's DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL, each
    after ``url_prefix`` if given, as for the instances."""
    prefix = _prefix(url_prefix)
    backend, series = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        return await anyio.to_thread.run_sync(_dicom_json, backend.retrieve_metadata, series, prefix)


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}/metadata")
async def retrieve_dicom_instance_metadata(
    entity_id: UUID,
    sop_instance_uid: str,
    url_prefix: Optional[str] = None,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> Response:
    """The header of one instance of the entity's DICOM series (WADO-RS metadata), with URLs relative to the entity's
    DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL, each after
    ``url_prefix`` if given, as for the instances."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    prefix = _prefix(url_prefix)
    backend, instance = await _dicom_location(session, stores, entity_id, access, sop_instance_uid)
    with _storage_errors():
        return await anyio.to_thread.run_sync(_dicom_json, backend.retrieve_instance_metadata, instance, prefix)


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}/frames/{frames}")
async def retrieve_dicom_frames(
    entity_id: UUID,
    sop_instance_uid: str,
    frames: str,
    accept: Optional[str] = Header(None),
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream the frames, comma-separated numbers from 1, of an instance of the entity's DICOM series in the media
    type the store negotiates from ``Accept``."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    _check(_FRAMES, frames, "frame list")
    numbers = [int(number) for number in frames.split(",")]
    return await _dicom_retrieve(
        session,
        stores,
        entity_id,
        access,
        lambda backend, instance: backend.retrieve_frames(instance, numbers, accept),
        sop_instance_uid,
    )


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}/bulkdata/{path:path}")
async def retrieve_dicom_bulkdata(
    entity_id: UUID,
    sop_instance_uid: str,
    path: str,
    accept: Optional[str] = Header(None),
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream a bulk data element of an instance of the entity's DICOM series, at the ``path`` a BulkDataURI names."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    _check(_BULKDATA_PATH, path, "bulk data path")
    return await _dicom_retrieve(
        session,
        stores,
        entity_id,
        access,
        lambda backend, instance: backend.retrieve_bulkdata(instance, path, accept),
        sop_instance_uid,
    )


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}/rendered")
async def retrieve_dicom_rendered(
    entity_id: UUID,
    sop_instance_uid: str,
    accept: Optional[str] = Header(None),
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream an instance of the entity's DICOM series rendered as an image by the store, in the media type it
    negotiates from ``Accept``. The rendering parameters (``viewport``, ``window``, ``quality``, ``annotation``,
    ``iccprofile``, ...) are ignored and not passed on: the store renders by its defaults. 501 for a series an S3
    store holds, which has no renderer."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    return await _dicom_retrieve(
        session,
        stores,
        entity_id,
        access,
        lambda backend, instance: backend.retrieve_rendered(instance, accept),
        sop_instance_uid,
    )


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}")
async def retrieve_dicom_instance(
    entity_id: UUID,
    sop_instance_uid: str,
    accept: Optional[str] = Header(None),
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream an instance of the entity's DICOM series, by default as ``multipart/related; type="application/dicom"``."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    return await _dicom_retrieve(
        session,
        stores,
        entity_id,
        access,
        lambda backend, instance: backend.retrieve_instance(instance, accept),
        sop_instance_uid,
    )


@router.get("/entities/{entity_id}/dicom")
async def retrieve_dicom_series(
    entity_id: UUID,
    accept: Optional[str] = Header(None),
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db, scope="function"),  # as for ``download``
    stores: Stores = Depends(get_stores),
) -> StreamingResponse:
    """Stream every instance of the entity's DICOM series, by default as
    ``multipart/related; type="application/dicom"``, as the store reads it."""
    return await _dicom_retrieve(
        session, stores, entity_id, access, lambda backend, series: backend.retrieve_series(series, accept)
    )
