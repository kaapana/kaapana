from __future__ import annotations

import logging
from collections import defaultdict
from contextlib import contextmanager
from typing import Dict, Iterator, List, Tuple
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.backends import Stores
from app.services.backends.base import StorageBackend, StorageError
from app.services.locations import list_locations

logger = logging.getLogger(__name__)


@contextmanager
def _storage_errors() -> Iterator[None]:
    """Map a ValueError to 400 and a StorageError to its own status instead of a 500."""
    try:
        yield
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except StorageError as exc:
        if exc.status_code >= 500 and exc.status_code != 501:  # 501: a read the store type lacks, no failure
            logger.warning("Store request failed: %s", exc.detail, exc_info=exc)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=exc.headers)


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


async def _locations_newest_first(
    session: AsyncSession, stores: Stores, entity_ids: List[UUID]
) -> Dict[UUID, List[Tuple[StorageBackend, BaseModel]]]:
    """The backend and locator of each location of the entities, by entity, newest first."""
    by_entity = defaultdict(list)
    for row in reversed(await list_locations(session, entity_ids)):
        backend = stores.backends.get(row.store_id)
        if backend is None:
            raise HTTPException(status_code=500, detail=f"Store '{row.store_id}' of a location is not configured")
        by_entity[row.entity_id].append((backend, backend.locator_model.model_validate(row.locator)))
    return by_entity
