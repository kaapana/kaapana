"""Reading one series over DICOMweb: WADO-RS retrieve and metadata and the QIDO-RS instance search below
``/studies/{study}/series/{series}``, passed on from storage-api.

data-api resolves the UIDs, as the caller, to the series entities carrying ``dicom-series:<SeriesInstanceUID>``
whose search record (``app.record``) names the study; the same series may be one entity per project, each holding
the same bytes, so the oldest the caller may read is taken. Every request resolves anew.

The URLs in a DICOM JSON answer lead to this service. A request through the platform gateway carries
``X-Forwarded-Prefix``, which traefik's strip-prefix middlewares set and remove from what a client sends; its URLs
are path-absolute under the service's root path, after ``/project/<id>`` if the request carries a ``Project``
header, which auth-backend alone sets there. A request sent to the service directly gets absolute URLs at the host
it was sent to.
"""

from __future__ import annotations

import re
from contextlib import AsyncExitStack, contextmanager
from typing import Dict, Iterator, Optional, Set, Tuple

import httpx
from data_api import DataClient
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import QueryParams

from app.auth import Access, get_access
from app.config import get_settings
from app.record import ENTRY_KEY
from app.storage import StorageApi
from app.upstream import _RETRIES, _project, _upstream

router = APIRouter(prefix="/studies/{study_uid}/series/{series_uid}")

# As storage-api checks them: they go into its URLs.
_UID = re.compile(r"^(?=.{1,64}$)[0-9]+(\.[0-9]+)*$")
_FRAMES = re.compile(r"^[1-9][0-9]{0,8}(,[1-9][0-9]{0,8})*$")
_BULKDATA_PATH = re.compile(r"^[0-9A-Fa-f]+(/[0-9A-Fa-f]+)*$")
_DICOM_JSON = "application/dicom+json"
# As storage-api sends them: what the store gives is untrusted.
_UNTRUSTED = {"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"}
_RETRIEVE_URL = "00081190"
_STUDY_UID, _SERIES_UID, _INSTANCE_NUMBER = "0020000D", "0020000E", "00200013"
# QIDO-RS names an attribute by its keyword or by its tag.
_MATCHED = {
    **{tag: tag for tag in ("00080018", "00080016", _INSTANCE_NUMBER)},
    "SOPInstanceUID": "00080018",
    "SOPClassUID": "00080016",
    "InstanceNumber": _INSTANCE_NUMBER,
}
_IGNORED = ("includefield", "fuzzymatching")
_FORBIDDEN = "Not allowed to read the data of this series"
_CHANGED = "An instance changed while it was read; send the request again"
_BUSY = "storage-api is busy; send the request again after Retry-After"
# storage-api's detail for a stored file it cannot serve, which names nothing but the instance.
_UNSERVABLE = re.compile(r"Instance [0-9]+(\.[0-9]+)*: .+", re.S)


def _check(pattern: re.Pattern, value: str, name: str) -> None:
    if not pattern.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")


def _check_series(study_uid: str, series_uid: str) -> None:
    _check(_UID, study_uid, "StudyInstanceUID")
    _check(_UID, series_uid, "SeriesInstanceUID")


def _no_series(study_uid: str, series_uid: str) -> str:
    return f"No series {series_uid} in study {study_uid}"


def _no_instance(study_uid: str, series_uid: str, sop_uid: str) -> str:
    return f"No instance {sop_uid} in series {series_uid} of study {study_uid}"


@contextmanager
def _busy() -> Iterator[None]:
    """storage-api's 503 that says when to come back, passed on with its Retry-After: the caller decides when."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        retry_after = exc.response.headers.get("retry-after")
        if exc.response.status_code != 503 or retry_after is None:
            raise
        raise HTTPException(status_code=503, detail=_BUSY, headers={"Retry-After": retry_after}) from exc


@contextmanager
def _from_storage(missing: str) -> Iterator[None]:
    """As ``_upstream`` for storage-api, with a fixed detail for a refusal but a 406, a 501 or a 422 for a stored file
    it cannot serve, ``missing`` for a 404, and a 503 that says when to come back passed on: storage-api's other
    details name the entity or its project, which a DICOMweb client never addresses."""
    try:
        with _upstream("storage-api"), _busy():
            yield
    except HTTPException as exc:
        if exc.status_code in (406, 501, 502, 503) or (exc.status_code == 422 and _UNSERVABLE.fullmatch(exc.detail)):
            raise
        detail = {403: _FORBIDDEN, 404: missing, 409: _CHANGED}.get(
            exc.status_code, f"storage-api answered {exc.status_code}"
        )
        raise HTTPException(status_code=exc.status_code, detail=detail, headers=exc.headers) from exc


async def _entity(access: Access, study_uid: str, series_uid: str) -> str:
    """The id of the series' entity; 404 alike for a series that is unknown, unreadable, of another study or
    without a search record."""
    where = {
        "type": "filter",
        "field": "alternative_identifiers",
        "op": "contains",
        "value": f"dicom-series:{series_uid}",
    }
    settings = get_settings()
    async with DataClient(settings.data_api_url, access.token, project=_project(access), retries=_RETRIES) as data:
        with _upstream("data-api"):
            cursor = None
            while True:
                page = await data.query(where, cursor=cursor, metadata_keys=[ENTRY_KEY])
                for entity in page["results"]:
                    if any(
                        entry["key"] == ENTRY_KEY and entry["data"].get("StudyInstanceUID") == study_uid
                        for entry in entity["metadata"]
                    ):
                        return entity["id"]
                cursor = page["next_cursor"]
                if cursor is None:
                    break
    raise HTTPException(status_code=404, detail=_no_series(study_uid, series_uid))


def _series_url(request: Request, access: Access, study_uid: str, series_uid: str) -> str:
    return _url(request, access, f"/studies/{study_uid}/series/{series_uid}")


def _url(request: Request, access: Access, path: str) -> str:
    """The URL of ``path`` on this service for whoever asked; see the module docstring."""
    if "x-forwarded-prefix" not in request.headers:
        return f"{request.url.scheme}://{request.url.netloc}{path}"
    # Exactly one leading slash: "//" would start a URL on another host.
    root = request.scope.get("root_path", "").strip("/")
    project = "" if access.project is None else f"/project/{access.project}"
    return project + (f"/{root}" if root else "") + path


def _below_series(url: object) -> bool:
    """Whether ``url`` is what storage-api names below the series' DICOM root: an instance, its metadata, frames or
    bulk data."""
    if not isinstance(url, str):
        return False
    kind, _, rest = url.partition("/")
    sop_uid, below, resource = rest.partition("/")
    part, _, value = resource.partition("/")
    return (
        kind == "instances"
        and bool(_UID.fullmatch(sop_uid))
        and (
            not below
            or resource == "metadata"
            or (part == "frames" and bool(_FRAMES.fullmatch(value)))
            or (part == "bulkdata" and bool(_BULKDATA_PATH.fullmatch(value)))
        )
    )


def _followable(datasets: list, series_url: str) -> list:
    """``datasets`` with each BulkDataURI and RetrieveURL, relative to the series' DICOM root in storage-api's answer,
    made a URL below ``series_url``; any other is dropped, so that no storage-api path or entity id leaves."""
    for dataset in datasets:
        for tag, attribute in dataset.items():
            if "BulkDataURI" in attribute:
                url = attribute.pop("BulkDataURI")
                if _below_series(url):
                    attribute["BulkDataURI"] = f"{series_url}/{url}"
            elif tag == _RETRIEVE_URL and "Value" in attribute:
                kept = [f"{series_url}/{url}" for url in attribute.pop("Value") if _below_series(url)]
                if kept:
                    attribute["Value"] = kept
            elif attribute.get("vr") == "SQ":
                _followable(attribute.get("Value", []), series_url)
    return datasets


class _PassedOn(StreamingResponse):
    """storage-api's answer, its body sent on as it arrives; ``closing`` closes the answer and its client once the
    response ends, also when the client leaves early: Starlette then only drops the iterator."""

    def __init__(self, upstream: httpx.Response, closing: AsyncExitStack) -> None:
        super().__init__(
            upstream.aiter_bytes(),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=_UNTRUSTED,
        )
        self._closing = closing

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._closing.aclose()


async def _retrieve(
    request: Request, access: Access, study_uid: str, series_uid: str, path: str, missing: str
) -> _PassedOn:
    entity_id = await _entity(access, study_uid, series_uid)
    async with AsyncExitStack() as stack:
        storage = await stack.enter_async_context(StorageApi(access))
        with _from_storage(missing):
            upstream = await stack.enter_async_context(
                storage.dicom_stream(entity_id, path, request.headers.get("accept"))
            )
        return _PassedOn(upstream, stack.pop_all())


def _instance_query(params: QueryParams) -> Tuple[Dict[str, Set], int, Optional[int]]:
    """The values each matched attribute must have one of, by tag, then ``offset`` and ``limit``; 400 for a parameter
    an instance search within the series does not support."""
    matching: Dict[str, Set] = {}
    paging = {"offset": 0, "limit": None}
    for name, value in params.multi_items():
        if name in _IGNORED:
            continue
        if name in paging:
            if not re.fullmatch(r"[0-9]{1,9}", value):
                raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")
            paging[name] = int(value)
            continue
        tag = _MATCHED.get(name)
        if tag is None:
            raise HTTPException(status_code=400, detail=f"Unsupported query parameter {name!r}")
        values = {part for part in re.split(r"[,\\]", value) if part}
        if tag == _INSTANCE_NUMBER:
            try:
                values = {int(part) for part in values}
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid InstanceNumber {value!r}") from None
        # An empty value matches every instance.
        if values:
            matching.setdefault(tag, set()).update(values)
    return matching, paging["offset"], paging["limit"]


def _value(instance: dict, tag: str):
    try:
        value = instance[tag]["Value"][0]
        return int(value) if tag == _INSTANCE_NUMBER else value
    except (KeyError, IndexError, TypeError, ValueError):
        return None


@router.get("")
async def retrieve_series(
    request: Request, study_uid: str, series_uid: str, access: Access = Depends(get_access)
) -> StreamingResponse:
    """Every instance of the series, by default as ``multipart/related; type="application/dicom"``."""
    _check_series(study_uid, series_uid)
    return await _retrieve(request, access, study_uid, series_uid, "", _no_series(study_uid, series_uid))


@router.get("/metadata")
async def retrieve_series_metadata(
    request: Request, study_uid: str, series_uid: str, access: Access = Depends(get_access)
) -> JSONResponse:
    """The header of each instance of the series."""
    _check_series(study_uid, series_uid)
    entity_id = await _entity(access, study_uid, series_uid)
    async with StorageApi(access) as storage:
        with _from_storage(_no_series(study_uid, series_uid)):
            datasets = await storage.dicom_metadata(entity_id)
    return JSONResponse(
        _followable(datasets, _series_url(request, access, study_uid, series_uid)), media_type=_DICOM_JSON
    )


@router.get("/instances")
async def search_instances(
    request: Request, study_uid: str, series_uid: str, access: Access = Depends(get_access)
) -> Response:
    """The series' instances, each with the study's and the series' UID, matched on SOPInstanceUID, SOPClassUID and
    InstanceNumber by keyword or tag and paged by ``offset`` and ``limit``; 204 if none matches."""
    _check_series(study_uid, series_uid)
    matching, offset, limit = _instance_query(request.query_params)
    entity_id = await _entity(access, study_uid, series_uid)
    async with StorageApi(access) as storage:
        with _from_storage(_no_series(study_uid, series_uid)):
            instances = await storage.dicom_instances(entity_id)
    matched = [
        instance for instance in instances if all(_value(instance, tag) in values for tag, values in matching.items())
    ]
    page = matched[offset:] if limit is None else matched[offset : offset + limit]
    if not page:
        return Response(status_code=204)
    for instance in page:
        instance.setdefault(_STUDY_UID, {"vr": "UI", "Value": [study_uid]})
        instance.setdefault(_SERIES_UID, {"vr": "UI", "Value": [series_uid]})
    return JSONResponse(_followable(page, _series_url(request, access, study_uid, series_uid)), media_type=_DICOM_JSON)


@router.get("/instances/{sop_uid}")
async def retrieve_instance(
    request: Request, study_uid: str, series_uid: str, sop_uid: str, access: Access = Depends(get_access)
) -> StreamingResponse:
    """One instance, by default as ``multipart/related; type="application/dicom"``."""
    _check_series(study_uid, series_uid)
    _check(_UID, sop_uid, "SOPInstanceUID")
    missing = _no_instance(study_uid, series_uid, sop_uid)
    return await _retrieve(request, access, study_uid, series_uid, f"instances/{sop_uid}", missing)


@router.get("/instances/{sop_uid}/metadata")
async def retrieve_instance_metadata(
    request: Request, study_uid: str, series_uid: str, sop_uid: str, access: Access = Depends(get_access)
) -> JSONResponse:
    """The header of one instance, in a one-element list."""
    _check_series(study_uid, series_uid)
    _check(_UID, sop_uid, "SOPInstanceUID")
    entity_id = await _entity(access, study_uid, series_uid)
    async with StorageApi(access) as storage:
        with _from_storage(_no_instance(study_uid, series_uid, sop_uid)):
            datasets = await storage.dicom_instance_metadata(entity_id, sop_uid)
    return JSONResponse(
        _followable(datasets, _series_url(request, access, study_uid, series_uid)), media_type=_DICOM_JSON
    )


@router.get("/instances/{sop_uid}/frames/{frames}")
async def retrieve_frames(
    request: Request, study_uid: str, series_uid: str, sop_uid: str, frames: str, access: Access = Depends(get_access)
) -> StreamingResponse:
    """Frames of one instance, comma-separated numbers from 1, in the media type the store negotiates from Accept."""
    _check_series(study_uid, series_uid)
    _check(_UID, sop_uid, "SOPInstanceUID")
    _check(_FRAMES, frames, "frame list")
    missing = _no_instance(study_uid, series_uid, sop_uid)
    return await _retrieve(request, access, study_uid, series_uid, f"instances/{sop_uid}/frames/{frames}", missing)


@router.get("/instances/{sop_uid}/bulkdata/{path:path}")
async def retrieve_bulkdata(
    request: Request, study_uid: str, series_uid: str, sop_uid: str, path: str, access: Access = Depends(get_access)
) -> StreamingResponse:
    """A bulk data element of one instance, at the path a BulkDataURI names."""
    _check_series(study_uid, series_uid)
    _check(_UID, sop_uid, "SOPInstanceUID")
    _check(_BULKDATA_PATH, path, "bulk data path")
    missing = _no_instance(study_uid, series_uid, sop_uid)
    return await _retrieve(request, access, study_uid, series_uid, f"instances/{sop_uid}/bulkdata/{path}", missing)


@router.get("/instances/{sop_uid}/rendered")
async def retrieve_rendered(
    request: Request, study_uid: str, series_uid: str, sop_uid: str, access: Access = Depends(get_access)
) -> StreamingResponse:
    """One instance rendered as an image by the store, in the media type it negotiates from Accept; 501 for a series
    stored as files. The rendering parameters (``viewport``, ``window``, ``quality``, ...) are ignored."""
    _check_series(study_uid, series_uid)
    _check(_UID, sop_uid, "SOPInstanceUID")
    missing = _no_instance(study_uid, series_uid, sop_uid)
    return await _retrieve(request, access, study_uid, series_uid, f"instances/{sop_uid}/rendered", missing)
