from __future__ import annotations

from collections.abc import AsyncIterator

from app.auth import Access, get_access
from app.db.session import AsyncSessionLocal, get_async_db
from app.models.query import QueryIndexRequest, QueryRequest, QueryResponse
from app.services.entity_query import (
    QueryTranslationError,
    SortResultTooLarge,
    execute_entity_query,
    prepare_query_index_statement,
)
from data_api_auth import Right
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from .helpers import StrictJSONRoute

router = APIRouter(prefix="/entities", tags=["entity-queries"], route_class=StrictJSONRoute)


@router.post("/query", response_model=QueryResponse, summary="Query data entities")
async def query_entities(
    request: QueryRequest, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> QueryResponse:
    try:
        results, total_count, next_cursor = await execute_entity_query(db, request, access.scope(Right.METADATA_READ))
    except SortResultTooLarge as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except QueryTranslationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return QueryResponse(results=results, next_cursor=next_cursor, total_count=total_count)


@router.post(
    "/query/index",
    response_class=StreamingResponse,
    summary="Stream IDs that match a query",
    description="Returns the full ordered list of entity IDs that match the provided query filter, allowing clients to hydrate large result sets without issuing thousands of cursor requests.",
)
async def stream_query_index(
    request: QueryIndexRequest, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> StreamingResponse:
    # Ignoring it would put the index out of step with /entities/query pages fetched with that sort.
    if request.sort is not None:
        raise HTTPException(
            status_code=400, detail="sort is not supported here: the index is always in creation order (created_at, id)"
        )
    try:
        total_count, stmt = await prepare_query_index_statement(db, request, access.scope(Right.METADATA_READ))
    except QueryTranslationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def iterator() -> AsyncIterator[bytes]:
        yield b'{"total_count":' + str(total_count).encode() + b',"items":['
        first = True
        async with AsyncSessionLocal() as stream_session:
            result = await stream_session.stream(stmt)
            try:
                async for entity_id in result.scalars():
                    prefix = b"" if first else b","
                    first = False
                    yield prefix + f'"{entity_id}"'.encode()
            finally:
                await result.close()
        yield b'],"next_cursor":null}'

    return StreamingResponse(iterator(), media_type="application/json")
