"""What storage-api needs to know about an entity: its record in data-api and the values of a store layout."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Dict, Iterator, List, Optional, Sequence, Union
from urllib.parse import quote
from uuid import UUID

import httpx
from data_api import DataClient, shared_http_client

from app.auth import Access
from app.config import get_settings
from app.registry import PacsStore, S3Store, check_folder_name, layout_variables

from .backends.base import StorageError

logger = logging.getLogger(__name__)

# Ids per data-api query, well below its largest page of 10000: each request, its id list and its answer, which
# holds only the metadata asked for, stay small.
_QUERY_LIMIT = 1000
_PERMISSIONS = "permissions"  # the metadata key of an entity's home project

_http: Optional[httpx.AsyncClient] = None
"""The client every request's data-api client in this worker process sends on, so that connections are reused; open
while ``shared_client`` runs."""
_unshared_warned = False


@asynccontextmanager
async def shared_client() -> AsyncIterator[None]:
    """Open ``_http`` while the worker process serves."""
    global _http
    async with shared_http_client() as _http:
        yield
    _http = None


def _shared() -> Optional[httpx.AsyncClient]:
    """``_http``; None, with one warning per process, if ``shared_client`` did not run: each request then builds a
    client of its own."""
    global _unshared_warned
    if _http is None and not _unshared_warned:
        _unshared_warned = True
        logger.warning("No shared HTTP client, as the app's lifespan did not run: every request builds its own")
    return _http


@contextmanager
def _data_api_errors() -> Iterator[None]:
    """Map a failed data-api request to a StorageError: a 4xx keeps its status, a 5xx or no answer is a 502."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise StorageError(status if status < 500 else 502, f"Data API answered {status}") from exc
    except httpx.HTTPError as exc:
        raise StorageError(502, "Data API unreachable") from exc


def _data_api(access: Access) -> DataClient:
    """A client of data-api as the caller, narrowed by the caller's ``Project`` header."""
    project = None if access.project is None else str(access.project)
    return DataClient(
        base_url=get_settings().data_api_url, access_token=access.token, project=project, http_client=_shared()
    )


async def get_entity(entity_id: UUID, access: Access, metadata_keys: Sequence[str] = (_PERMISSIONS,)) -> dict:
    """The entity record with only the metadata under ``metadata_keys``, by default its home project's, read from
    data-api as the caller; a StorageError with data-api's status if that fails."""
    async with _data_api(access) as client:
        with _data_api_errors():
            try:
                return await client.get_entity(str(entity_id), metadata_keys=list(metadata_keys))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    raise StorageError(404, f"Entity {entity_id} not found") from None
                raise


async def home_projects(entity_ids: List[UUID], access: Access) -> Dict[UUID, Optional[str]]:
    """The home project of each entity by id in request order, read from data-api as the caller in one query per
    ``_QUERY_LIMIT`` ids; 404 for the first id it does not return, a StorageError with data-api's status if a
    query fails. Only the projects are kept, not the records with all their metadata.
    """
    projects: Dict[UUID, Optional[str]] = {}
    async with _data_api(access) as client:
        for start in range(0, len(entity_ids), _QUERY_LIMIT):
            chunk = entity_ids[start : start + _QUERY_LIMIT]
            where = {"type": "filter", "field": "id", "op": "in", "value": [str(entity_id) for entity_id in chunk]}
            with _data_api_errors():
                page = await client.query(where, limit=len(chunk), metadata_keys=[_PERMISSIONS])
            # data-api answers in creation order, not in the order asked.
            found = {UUID(entity["id"]): home_project(entity) for entity in page["results"]}
            for entity_id in chunk:
                if entity_id not in found:
                    raise StorageError(404, f"Entity {entity_id} not found")
                projects[entity_id] = found[entity_id]
    return projects


def _metadata(entity: dict, key: str, field: str) -> object:
    for entry in entity.get("metadata", []):
        if entry.get("key") == key:
            return entry.get("data", {}).get(field)
    return None


def home_project(entity: dict) -> Optional[str]:
    return _metadata(entity, _PERMISSIONS, "project")


def upload_metadata_keys(store: Union[S3Store, PacsStore]) -> List[str]:
    """The metadata keys an upload to ``store`` reads: the home project's, and the ``<key>`` of each
    ``metadata.<key>.<field>`` in the store's layout."""
    keys = [_PERMISSIONS]
    for name in layout_variables(store.layout or ""):
        if name.startswith("metadata.") and (key := name.split(".")[1]) not in keys:
            keys.append(key)
    return keys


async def project_short_id(project_id: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            response = await client.get(f"{get_settings().aii_url}/projects/{quote(project_id, safe='')}")
        except httpx.HTTPError as exc:
            raise StorageError(502, "AII unreachable") from exc
    if response.status_code == 404:
        raise ValueError(f"Project {project_id} is not known to AII")
    if response.status_code != 200:
        raise StorageError(502, f"AII answered {response.status_code}")
    return response.json()["short_id"]


async def layout_values(store: S3Store, entity: dict) -> Dict[str, str]:
    """The values of the variables in the store's layout for ``entity``, except ``path``.

    ValueError if one has no value or is not a single folder name.
    """
    values: Dict[str, str] = {}
    for name in layout_variables(store.layout):
        if name == "path":
            continue
        if name == "entity_id":
            value = entity["id"]
        elif name in ("project_id", "project_short_id"):
            value = home_project(entity)
            if name == "project_short_id" and value is not None:
                value = await project_short_id(value)
        else:
            _, key, field = name.split(".")
            value = _metadata(entity, key, field)
        if value is None:
            raise ValueError(f"The entity has no value for layout variable {{{name}}}")
        values[name] = check_folder_name(name, value)
    return values
