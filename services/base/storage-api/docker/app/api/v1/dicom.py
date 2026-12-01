from __future__ import annotations

import re
from typing import Optional, Tuple
from uuid import UUID

import anyio.to_thread
from data_api_auth import Right
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.helpers import _ClosingStreamingResponse, _locations_newest_first, _storage_errors
from app.auth import Access, authenticate, get_access
from app.db.session import get_async_db
from app.models import BULKDATA_PATH_PATTERN, FRAMES_PATTERN, SOP_UID_PATTERN
from app.services.backends import Stores, get_stores
from app.services.backends.base import DicomReader
from app.services.entities import get_entity, home_project

router = APIRouter(tags=["dicom"], dependencies=[Depends(authenticate)])


_SOP_UID = re.compile(SOP_UID_PATTERN)
_FRAMES = re.compile(FRAMES_PATTERN)
_BULKDATA_PATH = re.compile(BULKDATA_PATH_PATTERN)
_DICOM_JSON = "application/dicom+json"
# As for ``download_location_file``; the PACS may also answer in any media type the forwarded Accept asks for.
_UNTRUSTED = {"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"}


def _check(pattern: re.Pattern, value: str, name: str) -> None:
    """400 unless ``value`` matches ``pattern``, before anything is looked up: it goes into a store URL."""
    if not pattern.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")


async def _dicom_location(
    session: AsyncSession, stores: Stores, entity_id: UUID, access: Access
) -> Tuple[DicomReader, BaseModel]:
    """The backend and locator of the entity's first location in download order (highest store
    ``download_precedence``, then newest) whose store type has DICOM reads, once the caller may read the entity's
    bytes; 501 if none of its locations has them."""
    with _storage_errors():
        entity = await get_entity(entity_id, access)
    access.require(Right.DATA_READ, entity_id, home_project(entity))
    located = (await _locations_newest_first(session, stores, [entity_id]))[entity_id]
    await session.close()  # as in ``download``
    if not located:
        raise HTTPException(status_code=404, detail=f"Entity {entity_id} has no location")
    in_order = sorted(located, key=lambda location: -location[0].config.download_precedence)  # stable: newest first
    readable = [(backend, locator) for backend, locator in in_order if isinstance(backend, DicomReader)]
    if not readable:
        store_type = located[0][0].config.type
        raise HTTPException(
            status_code=501, detail=f"DICOM reads from a store of type '{store_type}' are not supported yet"
        )
    return readable[0]


def _dicom_json(read, *args) -> JSONResponse:
    """``read(*args)`` as DICOM JSON, serialized in the worker thread that reads it: series metadata can be large."""
    return JSONResponse(read(*args), media_type=_DICOM_JSON)


async def _dicom_retrieve(
    session: AsyncSession, stores: Stores, entity_id: UUID, access: Access, retrieve
) -> StreamingResponse:
    """Stream what ``retrieve(backend, locator)`` opens in the store, in the media type the store gives it."""
    backend, locator = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        content_type, chunks = await anyio.to_thread.run_sync(retrieve, backend, locator)
    return _ClosingStreamingResponse(chunks, (), media_type=content_type, headers=_UNTRUSTED)


@router.get("/entities/{entity_id}/dicom/instances")
async def search_dicom_instances(
    entity_id: UUID,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> JSONResponse:
    """The instances of the entity's DICOM series as a QIDO-RS instance search answers them, with URLs relative to
    the entity's DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL."""
    backend, locator = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        return await anyio.to_thread.run_sync(_dicom_json, backend.search_instances, locator)


@router.get("/entities/{entity_id}/dicom/metadata")
async def retrieve_dicom_metadata(
    entity_id: UUID,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> JSONResponse:
    """The header of each instance of the entity's DICOM series (WADO-RS metadata), with URLs relative to the
    entity's DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL."""
    backend, locator = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        return await anyio.to_thread.run_sync(_dicom_json, backend.retrieve_metadata, locator)


@router.get("/entities/{entity_id}/dicom/instances/{sop_instance_uid}/metadata")
async def retrieve_dicom_instance_metadata(
    entity_id: UUID,
    sop_instance_uid: str,
    access: Access = Depends(get_access),
    session: AsyncSession = Depends(get_async_db),
    stores: Stores = Depends(get_stores),
) -> JSONResponse:
    """The header of one instance of the entity's DICOM series (WADO-RS metadata), with URLs relative to the entity's
    DICOM root ``/v1/entities/{entity_id}/dicom/``, trailing slash included, not to the request URL."""
    _check(_SOP_UID, sop_instance_uid, "SOPInstanceUID")
    backend, locator = await _dicom_location(session, stores, entity_id, access)
    with _storage_errors():
        return await anyio.to_thread.run_sync(
            _dicom_json, backend.retrieve_instance_metadata, locator, sop_instance_uid
        )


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
        lambda backend, locator: backend.retrieve_frames(locator, sop_instance_uid, numbers, accept),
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
        lambda backend, locator: backend.retrieve_bulkdata(locator, sop_instance_uid, path, accept),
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
        lambda backend, locator: backend.retrieve_instance(locator, sop_instance_uid, accept),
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
        session, stores, entity_id, access, lambda backend, locator: backend.retrieve_series(locator, accept)
    )
