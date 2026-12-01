from __future__ import annotations

from collections.abc import AsyncIterator

from app.auth import Access, get_access
from app.db.session import AsyncSessionLocal, get_async_db
from app.models.query import AggregateRequest, AggregateResponse, QueryIndexRequest, QueryRequest, QueryResponse
from app.services.entity_query import (
    AGGREGATE_TIMEOUT_SECONDS,
    AggregateNotReturnable,
    QueryTranslationError,
    SortResultTooLarge,
    execute_aggregate_query,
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
    "/query/aggregate",
    response_model=AggregateResponse,
    summary="Aggregate the entities that match a query, per value of a metadata field",
    description=(
        "Groups the entities that match `where` by their value at `group_by` and computes `aggregates` per group, "
        "a page of groups at a time. Only entities the caller may read metadata of are grouped and aggregated, "
        "exactly as /entities/query matches them. Groups are ordered by `sort`, ties broken by ascending key, so "
        "`offset` pages are stable while the data does not change. There is no total: ask for one more group "
        "than you show to learn whether more exist. Distinct values are read for the returned groups only, from "
        "the same snapshot as the other aggregates. Text is ordered and compared by code point, not by the "
        "database's locale, so every database answers alike. A path that is not 'metadata.<key>.<path>' or deeper "
        "than 100 levels, or a `sort.by` naming no aggregate or a distinct one, is a 400. An aggregation running "
        f"longer than {AGGREGATE_TIMEOUT_SECONDS} s is stopped and answered with 422: narrow the query."
    ),
)
async def aggregate_entities(
    request: AggregateRequest, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> AggregateResponse:
    try:
        groups = await execute_aggregate_query(db, request, access.scope(Right.METADATA_READ))
    except AggregateNotReturnable as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except QueryTranslationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AggregateResponse(groups=groups)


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
