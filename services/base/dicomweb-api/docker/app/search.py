"""Searching over DICOMweb (QIDO-RS): the studies, the series, and the instances of one study.

Studies and series have no entity of their own. data-api's aggregate query groups the series entities whose search
record (``app.record``) the caller may read by StudyInstanceUID or SeriesInstanceUID and computes each answer's
values per group, one page of groups per call. A record attribute is answered with its greatest value in the group,
deterministic should the records of a study disagree. A series held in several projects is one entity per project
but one group: it is answered once and counted once in NumberOfStudyRelatedSeries, while
NumberOfStudyRelatedInstances adds up the instances of every entity, so it counts such a series more than once for a
caller who reads several of those projects without a ``Project`` header.

Free text (person names, LO, SH, ST, LT and UT values) matches regardless of case, everything else exactly. A
multi-valued attribute matches by single values only and is left out of the answers: the aggregate query takes no
list values. A record whose UID is not one is left out of every answer. Before data-api holds the record's schema,
nothing is found.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Dict, List, Optional, Sequence, Tuple

import httpx
from data_api import DataClient
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import QueryParams

from app.auth import Access, get_access
from app.config import get_settings
from app.record import ENTRY_KEY, INSTANCE_COUNT, Attribute, Levels, search_attributes
from app.series import (
    _DICOM_JSON,
    _SERIES_UID,
    _STUDY_UID,
    _UID,
    _check,
    _followable,
    _from_storage,
    _instance_query,
    _series_url,
    _url,
    _value,
)
from app.storage import StorageApi
from app.upstream import _RETRIES, _detail, _project, _upstream

logger = logging.getLogger(__name__)
router = APIRouter()

# The aggregate query's maximum, also the default: it groups every match whatever the page size, and a smaller
# default would cut the series list of a viewer that does not page short.
_LIMIT = 1000
_CONCURRENT_READS = 8
_RECORD = f"metadata.{ENTRY_KEY}."
_STUDY_KEY, _SERIES_KEY = f"{_RECORD}StudyInstanceUID", f"{_RECORD}SeriesInstanceUID"
_TAG = re.compile(r"[0-9A-Fa-f]{8}")
# PS3.4 C.2.2.2.4 and C.2.2.2.5.
_WILDCARD_VRS = {"AE", "CS", "LO", "LT", "PN", "SH", "ST", "UC", "UR", "UT"}
_RANGE_FORMATS = {
    "DA": re.compile(r"[0-9]{8}"),
    "TM": re.compile(r"[0-9]{2}([0-9]{2}([0-9]{2}(\.[0-9]{1,6})?)?)?"),
    "DT": re.compile(r"[0-9]{4}([0-9]{2}){0,5}(\.[0-9]{1,6})?"),
}
# What a user types into a viewer's search field, which says nothing of its case.
_TEXT_VRS = {"PN", "LO", "SH", "ST", "LT", "UT"}
_STUDY_UID_ATTRIBUTE = Attribute.of("StudyInstanceUID")
_MODALITIES = Attribute.of("ModalitiesInStudy")
_STUDY_SERIES = Attribute.of("NumberOfStudyRelatedSeries")
_STUDY_INSTANCES = Attribute.of("NumberOfStudyRelatedInstances")
_RETRIEVE = Attribute.of("RetrieveURL")
# PS3.18 8.3.4.2; the placeholder is the service's base URI.
_FUZZY_WARNING = "299 {}: The fuzzymatching parameter is not supported. Only literal matching has been performed."
_TOO_LONG = "The search took too long; narrow it"

_Named = Tuple[Attribute, str]
"""An attribute matched on, and the name its errors give it."""


def _node(field: str, op: str, value, ignore_case: bool = False) -> dict:
    node = {"type": "filter", "field": field, "op": op, "value": value}
    if ignore_case:
        node["ignore_case"] = True
    return node


def _group(op: str, children: List[dict]) -> dict:
    return children[0] if len(children) == 1 else {"type": "group", "op": op, "children": children}


def _range(attribute: Attribute, name: str, value: str) -> dict:
    """``<low>-<high>``, either bound left out; the high bound includes every value it is a prefix of, as the time
    ``1800`` includes 18:00:30."""
    low, _, high = value.partition("-")
    if not (low or high) or not all(_RANGE_FORMATS[attribute.vr].fullmatch(bound) for bound in (low, high) if bound):
        raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")
    field = _RECORD + attribute.keyword
    bounds = [_node(field, "gte", low)] if low else []
    if high:
        bounds.append(_group("or", [_node(field, "lte", high), _node(field, "starts_with", high)]))
    return _group("and", bounds)


def _single(attribute: Attribute, name: str, value: str):
    """``value`` as the record holds it."""
    if attribute.vr == "UI":
        _check(_UID, value, name)
    elif attribute.vr in _RANGE_FORMATS:
        _check(_RANGE_FORMATS[attribute.vr], value, name)
    try:
        return attribute._value(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}") from None


def _filter(attribute: Attribute, name: str, sent: List[str]) -> Optional[dict]:
    """The data-api filter matching ``attribute`` against any of the values sent for it; None for universal
    matching. 400 for a value it cannot be matched against."""
    if attribute.vr in ("UI", "CS"):
        # No UID or code holds a comma or a backslash, so either separates a list of them.
        sent = [part for value in sent for part in re.split(r"[,\\]", value) if part] or [""]
    field, text = _RECORD + attribute.keyword, attribute.vr in _TEXT_VRS
    universal, exact, alternatives = False, [], []
    for value in sent:
        if not value or (attribute.vr in _WILDCARD_VRS and not value.strip("*")):
            universal = True
        elif "?" in value:
            raise HTTPException(status_code=400, detail=f"The ? wildcard in {name} cannot be matched")
        elif attribute.vr in _WILDCARD_VRS and "*" in value:
            alternatives.append(_node(field, "matches", value.replace("\\", "\\\\"), text))
        elif attribute.vr in _RANGE_FORMATS and "-" in value:
            alternatives.append(_range(attribute, name, value))
        else:
            exact.append(_single(attribute, name, value))
    if alternatives and attribute.multiple:
        raise HTTPException(status_code=400, detail=f"{name} has several values and matches only single values")
    if universal:
        return None
    if exact:
        alternatives.append(_node(field, "contains" if attribute.multiple else "in", exact, text))
    return _group("or", alternatives)


def _names(attributes: Sequence[Attribute]) -> Dict[str, _Named]:
    return {
        name: (attribute, attribute.keyword) for attribute in attributes for name in (attribute.keyword, attribute.tag)
    }


def _named(names: Dict[str, _Named], name: str) -> Optional[_Named]:
    return names.get(name.upper() if _TAG.fullmatch(name) else name)


def _filters(sent: Dict[_Named, List[str]]) -> List[dict]:
    return [node for (attribute, name), values in sent.items() if (node := _filter(attribute, name, values))]


def _search_query(params: QueryParams, names: Dict[str, _Named]) -> Tuple[List[dict], int, int]:
    """The filters of the matched attributes, then ``offset`` and ``limit``; 400 for a parameter that is neither
    one of a search nor an attribute ``names`` holds by keyword or tag."""
    sent: Dict[_Named, List[str]] = {}
    paging = {"offset": 0, "limit": _LIMIT}
    for name, value in params.multi_items():
        if name in ("includefield", "fuzzymatching"):
            continue
        if name in paging:
            if not re.fullmatch(r"[0-9]{1,9}", value):
                raise HTTPException(status_code=400, detail=f"Invalid {name} {value!r}")
            paging[name] = int(value)
            continue
        named = _named(names, name)
        if named is None:
            raise HTTPException(status_code=400, detail=f"Unsupported query parameter {name!r}")
        sent.setdefault(named, []).append(value)
    return _filters(sent), paging["offset"], min(paging["limit"], _LIMIT)


def _is_uid(value) -> bool:
    return isinstance(value, str) and _UID.fullmatch(value) is not None


def _valid(groups: List[dict], also: Optional[str] = None) -> List[dict]:
    """The groups whose key, and whose aggregate ``also``, are UIDs. A record with an invalid UID would go into URLs
    and further calls, so the others are logged and left out."""

    def uids(group: dict) -> bool:
        return _is_uid(group["key"]) and (also is None or _is_uid(group["aggregates"][also]))

    valid = [group for group in groups if uids(group)]
    if len(valid) < len(groups):
        first = next(group["key"] for group in groups if not uids(group))
        logger.warning(
            "Left out %d search records with an invalid UID, first the group %r", len(groups) - len(valid), first
        )
    return valid


def _data(access: Access) -> DataClient:
    return DataClient(get_settings().data_api_url, access.token, project=_project(access), retries=_RETRIES)


async def _levels(access: Access) -> Optional[Levels]:
    async with _data(access) as data:
        with _upstream("data-api"):
            return await search_attributes(data)


def _greatest(attributes: Sequence[Attribute]) -> Dict[str, dict]:
    return {attribute.keyword: {"op": "max", "field": _RECORD + attribute.keyword} for attribute in attributes}


async def _aggregate(
    data: DataClient,
    group_by: str,
    aggregates: Dict[str, dict],
    filters: List[dict],
    sort: Optional[dict],
    offset: int,
    limit: int,
) -> List[dict]:
    """One page of groups. data-api answers 422 for an aggregation it cannot answer: one that ran too long is a 504,
    as is no answer in time, any other (too many distinct values in a group, too large an answer) a 502."""
    if limit == 0:
        return []
    where = {"type": "group", "op": "and", "children": filters} if filters else None
    with _upstream("data-api"):
        try:
            answer = await data.aggregate(group_by, aggregates, where=where, sort=sort, offset=offset, limit=limit)
        except httpx.ReadTimeout as exc:
            raise HTTPException(status_code=504, detail=_TOO_LONG) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise
            detail = _detail("data-api", exc.response)
            if "took longer than" in detail:
                raise HTTPException(status_code=504, detail=_TOO_LONG) from exc
            raise HTTPException(status_code=502, detail=f"data-api cannot answer the search: {detail}") from exc
    return answer["groups"]


def _dataset(attributes: Sequence[Attribute], values: dict) -> dict:
    return {attribute.tag: attribute.write(values.get(attribute.keyword)) for attribute in attributes}


def _answer(request: Request, access: Access, datasets: List[dict]) -> Response:
    """``datasets``, 204 if none; with the warning PS3.18 asks for if fuzzy matching was asked for."""
    fuzzy = any(value.lower() == "true" for value in request.query_params.getlist("fuzzymatching"))
    headers = {"Warning": _FUZZY_WARNING.format(_url(request, access, ""))} if fuzzy else None
    if not datasets:
        return Response(status_code=204, headers=headers)
    return JSONResponse(datasets, media_type=_DICOM_JSON, headers=headers)


@router.get("/studies")
async def search_studies(request: Request, access: Access = Depends(get_access)) -> Response:
    """The studies of the series the caller may read, newest StudyDate first, then, and without a StudyDate last, by
    StudyInstanceUID; matched on the study attributes and on ModalitiesInStudy, free text regardless of case, and
    answered with the numbers of all the study's series; 204 if none matches.

    A study matches if one of its series meets every condition, ModalitiesInStudy by its Modality: a study none of
    whose series holds every filtered attribute is not found, as when its only series of the modality asked for
    lacks the AccessionNumber asked for. A filtered search is ordered by the StudyDate of the matching series."""
    levels = await _levels(access)
    if levels is None:
        return _answer(request, access, [])
    study, series = levels
    [modality] = [attribute for attribute in series if attribute.keyword == "Modality"]
    names = {**_names(study), **dict.fromkeys((_MODALITIES.keyword, _MODALITIES.tag), (modality, _MODALITIES.keyword))}
    filters, offset, limit = _search_query(request.query_params, names)
    returned = [attribute for attribute in study if not attribute.multiple]
    aggregates = {
        **_greatest([attribute for attribute in returned if attribute.keyword != "StudyInstanceUID"]),
        _MODALITIES.keyword: {"op": "distinct", "field": _RECORD + "Modality"},
        _STUDY_SERIES.keyword: {"op": "count_distinct", "field": _SERIES_KEY},
        _STUDY_INSTANCES.keyword: {"op": "sum", "field": _RECORD + INSTANCE_COUNT},
    }
    sort = {"by": "StudyDate", "direction": "desc"} if "StudyDate" in aggregates else None
    async with _data(access) as data:
        # A filter on the group key keeps every series of a study in its group; any other leaves only the matching
        # series, so then the page of studies comes first and their numbers from all their series after.
        if all(node.get("field") == _STUDY_KEY for node in filters):
            groups = _valid(await _aggregate(data, _STUDY_KEY, aggregates, filters, sort, offset, limit))
        else:
            ordering = {} if sort is None else {"StudyDate": aggregates["StudyDate"]}
            page = _valid(await _aggregate(data, _STUDY_KEY, ordering, filters, sort, offset, limit))
            keys = [group["key"] for group in page]
            whole = await _aggregate(data, _STUDY_KEY, aggregates, [_node(_STUDY_KEY, "in", keys)], None, 0, len(keys))
            by_key = {group["key"]: group for group in whole}
            groups = [by_key[key] for key in keys if key in by_key]
    attributes = [*returned, _MODALITIES, _STUDY_SERIES, _STUDY_INSTANCES]
    datasets = [_dataset(attributes, {"StudyInstanceUID": group["key"], **group["aggregates"]}) for group in groups]
    return _answer(request, access, datasets)


async def _search_series(request: Request, access: Access, study_uid: Optional[str]) -> Response:
    levels = await _levels(access)
    if levels is None:
        return _answer(request, access, [])
    study, series = levels
    filters, offset, limit = _search_query(request.query_params, _names([*study, *series]))
    within = [] if study_uid is None else [_node(_STUDY_KEY, "eq", study_uid)]
    # A search across studies answers the study attributes too (PS3.18 10.6.3.3.2).
    answered = [_STUDY_UID_ATTRIBUTE] if study_uid is not None else study
    returned = [attribute for attribute in [*answered, *series] if not attribute.multiple]
    aggregates = _greatest([attribute for attribute in returned if attribute.keyword != "SeriesInstanceUID"])
    async with _data(access) as data:
        groups = await _aggregate(data, _SERIES_KEY, aggregates, [*filters, *within], None, offset, limit)
    datasets = []
    for group in _valid(groups, "StudyInstanceUID"):
        values = {"SeriesInstanceUID": group["key"], **group["aggregates"]}
        dataset = _dataset(returned, values)
        url = _series_url(request, access, values["StudyInstanceUID"], group["key"])
        dataset[_RETRIEVE.tag] = _RETRIEVE.write(url)
        datasets.append(dataset)
    return _answer(request, access, datasets)


@router.get("/series")
async def search_series(request: Request, access: Access = Depends(get_access)) -> Response:
    """The series the caller may read, by SeriesInstanceUID, matched on the series and the study attributes, free text
    regardless of case, and answered with both; 204 if none matches."""
    return await _search_series(request, access, None)


@router.get("/studies/{study_uid}/series")
async def search_study_series(request: Request, study_uid: str, access: Access = Depends(get_access)) -> Response:
    """The series of the study the caller may read, by SeriesInstanceUID, matched on the series and the study
    attributes, free text regardless of case; 204 if none matches."""
    _check(_UID, study_uid, "StudyInstanceUID")
    return await _search_series(request, access, study_uid)


async def _series_entities(access: Access, study_uid: str, filters: List[dict]) -> Dict[str, str]:
    """The entity of each series of the study matching ``filters`` by SeriesInstanceUID, of several the oldest the
    caller may read, as for one series (``app.series``); a record whose SeriesInstanceUID is not one is logged and
    left out, as in ``_valid``."""
    where = _group("and", [_node(_STUDY_KEY, "eq", study_uid), *filters])
    entities: Dict[str, str] = {}
    invalid = []
    async with _data(access) as data:
        with _upstream("data-api"):
            cursor = None
            while True:
                page = await data.query(where, cursor=cursor, metadata_keys=[ENTRY_KEY])
                for entity in page["results"]:
                    [record] = [entry["data"] for entry in entity["metadata"] if entry["key"] == ENTRY_KEY]
                    series_uid = record.get("SeriesInstanceUID")
                    if _is_uid(series_uid):
                        entities.setdefault(series_uid, entity["id"])
                    else:
                        invalid.append(series_uid)
                cursor = page["next_cursor"]
                if cursor is None:
                    break
    if invalid:
        logger.warning("Left out %d search records with an invalid UID, first the series %r", len(invalid), invalid[0])
    return entities


async def _instance_lists(storage: StorageApi, entity_ids: List[str]) -> List[List[dict]]:
    """The instance list of each entity, empty for one storage-api will not list, at most ``_CONCURRENT_READS`` read at
    once; any other failure cancels the rest."""
    reads = asyncio.Semaphore(_CONCURRENT_READS)

    async def instances(entity_id: str) -> List[dict]:
        async with reads:
            try:
                return await storage.dicom_instances(entity_id)
            except httpx.HTTPStatusError as exc:
                # No location or no instances (404), or no right to the series' data (403): the rest still answers.
                if exc.response.status_code not in (403, 404):
                    raise
                return []

    tasks = [asyncio.create_task(instances(entity_id)) for entity_id in entity_ids]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()


@router.get("/studies/{study_uid}/instances")
async def search_study_instances(request: Request, study_uid: str, access: Access = Depends(get_access)) -> Response:
    """The instances of the study's series, series after series by SeriesInstanceUID, each with the study's and its
    series' UID. The series attributes select the series, matched as in a series search, free text regardless of
    case; the instances are matched and paged as within one series. A series whose instances storage-api will not
    list for the caller is left out. 404 for a study without a series the caller may read unless series attributes
    were sent, 204 if no series or instance matches."""
    _check(_UID, study_uid, "StudyInstanceUID")
    levels = await _levels(access)
    if levels is None:
        raise HTTPException(status_code=404, detail=f"No study {study_uid}")
    names = _names(levels[1])
    selecting: Dict[_Named, List[str]] = {}
    rest = []
    for name, value in request.query_params.multi_items():
        named = _named(names, name)
        if named is None:
            rest.append((name, value))
        else:
            selecting.setdefault(named, []).append(value)
    matching, offset, limit = _instance_query(QueryParams(rest))
    filters = _filters(selecting)
    entities = await _series_entities(access, study_uid, filters)
    if not entities:
        if filters:
            return _answer(request, access, [])
        raise HTTPException(status_code=404, detail=f"No study {study_uid}")
    series_uids = sorted(entities)
    async with StorageApi(access) as storage:
        with _from_storage(f"No study {study_uid}"):
            lists = await _instance_lists(storage, [entities[series_uid] for series_uid in series_uids])
    matched = [
        (series_uid, instance)
        for series_uid, instances in zip(series_uids, lists)
        for instance in instances
        if all(_value(instance, tag) in values for tag, values in matching.items())
    ]
    page = matched[offset:] if limit is None else matched[offset : offset + limit]
    for series_uid, instance in page:
        instance.setdefault(_STUDY_UID, {"vr": "UI", "Value": [study_uid]})
        instance.setdefault(_SERIES_UID, {"vr": "UI", "Value": [series_uid]})
        _followable([instance], _series_url(request, access, study_uid, series_uid))
    return _answer(request, access, [instance for _, instance in page])
