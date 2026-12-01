"""Async client for the Kaapana Data API.

Covers the read/query and write operations Python callers use today: query +
entity lookup + dataset resolution, plus entity creation, metadata-schema
registration, metadata attachment and artifact upload. It contains NO
store-access logic — fetching the underlying bytes is the Storage API's job (see
``StorageClient``).
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Union

import httpx

from data_api._http import (
    RETRIES,
    SharedClient,
    default_data_api_url,
    project_headers,
    request_with_retries,
    token_auth,
)

logger = logging.getLogger(__name__)

CONTAINS_LINK_TYPE = "contains"


class DataClient:
    """Async HTTP client for the Data API.

    Use as an async context manager so the underlying ``httpx.AsyncClient`` is
    closed::

        async with DataClient(access_token=get_token, project=project_id) as data:
            ids = await data.query_index(where={...})

    ``access_token`` is a token or a callable returning one (see ``token_auth``); ``project`` narrows
    every request to that project; ``retries`` is how often a request is resent after a transport error or a
    429/5xx answer (see ``request_with_retries``). ``http_client``, an ``httpx.AsyncClient`` the caller owns and
    shares (see ``shared_http_client``), carries the requests instead of a client of its own, which ``transport`` is
    then unused for; closing leaves it open (see ``SharedClient``).
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        access_token: Union[str, Callable[[], str], None] = None,
        timeout: int = 30,
        *,
        project: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        retries: int = RETRIES,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        self.base_url = (base_url or default_data_api_url()).rstrip("/")
        self.access_token = access_token
        self.timeout = timeout
        self.retries = retries
        if http_client is None:
            self._client = httpx.AsyncClient(
                timeout=timeout,
                auth=token_auth(access_token),
                headers=project_headers(project),
                transport=transport,
            )
        else:
            self._client = SharedClient(http_client, access_token, project, timeout)

    async def __aenter__(self) -> "DataClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ read
    async def query(
        self,
        where: Optional[dict] = None,
        cursor: Optional[str] = None,
        limit: int = 100,
        metadata_keys: Optional[List[str]] = None,
    ) -> dict:
        """Run a paged query, returning the raw QueryResponse dict.

        ``metadata_keys`` limits each result's metadata to the entries with those keys (``[]``: none).
        """
        payload: Dict[str, Any] = {"where": where, "limit": limit}
        if cursor:
            payload["cursor"] = cursor
        if metadata_keys is not None:
            payload["metadata_keys"] = metadata_keys
        response = await request_with_retries(
            self._client, "POST", f"{self.base_url}/entities/query", json=payload, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def aggregate(
        self,
        group_by: str,
        aggregates: Optional[Dict[str, dict]] = None,
        where: Optional[dict] = None,
        sort: Optional[dict] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict:
        """Group the entities matching ``where`` by their value at ``group_by`` and compute ``aggregates``
        per group, returning one page of the raw AggregateResponse dict (``{"groups": [...]}``).

        ``aggregates`` maps a name of your choice to ``{"op": ..., "field": "metadata.<key>.<path>"}``; there
        is no total, so ask for ``limit + 1`` groups to learn whether another page exists::

            await data.aggregate("metadata.series.study", {"series": {"op": "count"}}, limit=26)
        """
        payload: Dict[str, Any] = {
            "where": where,
            "group_by": group_by,
            "aggregates": aggregates or {},
            "offset": offset,
            "limit": limit,
        }
        if sort is not None:
            payload["sort"] = sort
        response = await request_with_retries(
            self._client, "POST", f"{self.base_url}/entities/query/aggregate", json=payload, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def query_index(self, where: Optional[dict] = None) -> List[str]:
        """Resolve a query to the full ordered list of matching entity IDs.

        This is the freeze primitive: ``/entities/query/index`` streams a single
        JSON object containing every matching ID (paginated via ``next_cursor``).
        """
        ids: List[str] = []
        cursor: Optional[str] = None
        while True:
            payload: Dict[str, Any] = {"where": where}
            if cursor:
                payload["cursor"] = cursor
            response = await request_with_retries(
                self._client,
                "POST",
                f"{self.base_url}/entities/query/index",
                json=payload,
                retries=self.retries,
            )
            response.raise_for_status()
            data = response.json()
            ids.extend(data.get("items", []))
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return ids

    async def get_entity(self, entity_id: str, metadata_keys: Optional[List[str]] = None) -> dict:
        """Fetch an entity record.

        ``metadata_keys`` limits its metadata to the entries with those keys (``[]``: none).
        """
        params = None
        if metadata_keys is not None:
            # httpx sends no parameter for an empty list, which would ask for all metadata; "" is no key.
            params = {"metadata_keys": metadata_keys or [""]}
        response = await request_with_retries(
            self._client, "GET", f"{self.base_url}/entities/{entity_id}", params=params, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def resolve_dataset_members(self, dataset_entity_id: str, extra_where: Optional[dict] = None) -> List[str]:
        """Resolve a dataset entity to its member IDs via ``contains`` links.

        Uses ``descendant_of`` so it composes (optionally ANDed with
        ``extra_where``) into a single index query. NOTE: ``descendant_of`` is
        recursive, so members of nested sub-datasets are included.
        """
        member_filter = {
            "type": "filter",
            "field": "links",
            "op": "descendant_of",
            "value": {
                "entity_id": dataset_entity_id,
                "link_type": CONTAINS_LINK_TYPE,
            },
        }
        if extra_where is None:
            where: dict = member_filter
        else:
            where = {
                "type": "group",
                "op": "and",
                "children": [member_filter, extra_where],
            }
        return await self.query_index(where)

    # ----------------------------------------------------------------- write
    async def register_metadata_schema(self, key: str, schema: dict) -> dict:
        """Register (or replace) the JSON schema for a metadata key.

        ``POST /metadata/keys/{key}`` is register-or-replace, so this is idempotent.
        """
        response = await request_with_retries(
            self._client, "POST", f"{self.base_url}/metadata/keys/{key}", json=schema, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def list_metadata_keys(self) -> List[str]:
        """Return the metadata keys that have a registered schema."""
        response = await request_with_retries(
            self._client, "GET", f"{self.base_url}/metadata/keys", retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def get_metadata_schema(self, key: str) -> Optional[dict]:
        """The JSON schema registered for a metadata key, None if there is none."""
        response = await request_with_retries(
            self._client, "GET", f"{self.base_url}/metadata/keys/{key}", retries=self.retries
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["schema"]

    async def create_entity(self, entity: dict) -> dict:
        """Create an entity; the server mints ``id`` when omitted and answers 409 if it already exists."""
        response = await request_with_retries(
            self._client, "POST", f"{self.base_url}/entities", json=entity, idempotent=False, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def ensure_entity(self, where: dict, entity: dict) -> dict:
        """Atomically get-or-create: return the entity matching ``where``, or
        create ``entity`` if none matches.

        The server runs the find-then-create in a SERIALIZABLE transaction, so
        concurrent callers passing the same ``where`` converge on a single entity
        (no duplicate is created in a race). The ``where`` query — the same DSL as
        :meth:`query` — alone defines identity; ``entity`` is created verbatim only
        when nothing matches, so its ``id`` should be a fresh ``uuid4`` (it is
        discarded when an existing match wins).

        Returns the raw ``{"created": bool, "entity": {...}}`` response; read the
        resolved id from ``result["entity"]["id"]``. Safe to retry on transport
        errors (the endpoint is idempotent on ``where``).
        """
        payload = {"where": where, "entity": entity}
        response = await request_with_retries(
            self._client, "POST", f"{self.base_url}/entities/ensure", json=payload, retries=self.retries
        )
        response.raise_for_status()
        return response.json()

    async def attach_metadata(
        self,
        entity_id: str,
        key: str,
        data: dict,
        artifacts: Optional[list] = None,
    ) -> dict:
        """Attach (or replace) a metadata entry on an entity.

        The key's schema must be registered first or the Data API returns 4xx.
        """
        payload = {"key": key, "data": data, "artifacts": artifacts or []}
        response = await request_with_retries(
            self._client,
            "POST",
            f"{self.base_url}/entities/{entity_id}/metadata",
            json=payload,
            retries=self.retries,
        )
        response.raise_for_status()
        return response.json()

    async def create_link(
        self,
        source_id: str,
        target_id: str,
        link_type: str = CONTAINS_LINK_TYPE,
        properties: Optional[dict] = None,
    ) -> dict:
        """Create a directed, typed link from ``source_id`` to ``target_id``.

        The default ``link_type`` is ``contains``, the tree edge used for dataset
        membership: the dataset entity is the source, the member entity the
        target (mirrors :meth:`resolve_dataset_members`, which walks descendants).

        Raises ``httpx.HTTPStatusError`` on failure. A 409 means an identical
        ``(source_id, target_id, link_type)`` edge already exists — callers that
        want idempotency should catch and ignore it.
        """
        payload = {
            "target_id": target_id,
            "link_type": link_type,
            "properties": properties or {},
        }
        response = await request_with_retries(
            self._client,
            "POST",
            f"{self.base_url}/entities/{source_id}/links",
            json=payload,
            retries=self.retries,
        )
        response.raise_for_status()
        return response.json()

    async def upload_artifact(
        self,
        entity_id: str,
        key: str,
        artifact_id: str,
        content: Any,
        *,
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> dict:
        """Upload a binary artifact for a metadata entry (multipart ``file=``).

        Not retried: the multipart body would be consumed on the first attempt.
        ``content`` may be bytes or a binary file object.
        """
        files = {
            "file": (
                filename or artifact_id,
                content,
                content_type or "application/octet-stream",
            )
        }
        response = await self._client.post(
            f"{self.base_url}/entities/{entity_id}/metadata/{key}/artifacts/{artifact_id}",
            files=files,
        )
        response.raise_for_status()
        return response.json()
