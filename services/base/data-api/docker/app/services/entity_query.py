from __future__ import annotations

import json
import math
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.auth import in_scope, restrict
from app.config import get_settings
from app.db.models import DataEntityORM, EntityLinkORM, MetadataEntryORM, MetadataSchemaORM
from app.models.domain import DataEntity
from app.models.query import (
    MAX_DISTINCT_RESPONSE,
    MAX_DISTINCT_VALUES,
    AggregateGroup,
    AggregateRequest,
    AggregateSort,
    FilterNode,
    GroupNode,
    QueryIndexRequest,
    QueryNode,
    QueryOp,
    QueryRequest,
    SortSpec,
)
from app.services import entity_repository
from sqlalchemy import (
    Select,
    and_,
    any_,
    bindparam,
    case,
    cast,
    column,
    distinct,
    exists,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by, array
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import Boolean, Integer, Numeric, Text


@dataclass(frozen=True)
class ParsedMetadataField:
    key: str
    path: tuple[str, ...]


class QueryTranslationError(Exception):
    """Raised when a QueryRequest cannot be represented with SQL filters."""


class SortResultTooLarge(Exception):
    """A metadata-path sort would sort more rows than ``MAX_SORT_RESULT_SIZE``.

    Index-backed sorts (created_at / id) are never raised; only the in-memory
    JSONB-path sort is capped to protect the DB on broad-constraint queries.
    """


async def execute_entity_query(
    session: AsyncSession,
    request: QueryRequest,
    scope: frozenset[UUID] | None,
) -> tuple[list[DataEntity], int, UUID | None]:
    predicate = _scoped_predicate(request.where, scope)
    total_count = await _count_entities(session, predicate)

    limit = request.limit or 100
    stmt = entity_repository._entity_select(request.metadata_keys)
    if predicate is not None:
        stmt = stmt.where(predicate)

    if request.sort is not None:
        stmt = await _apply_sorted_page(session, stmt, request, total_count, limit, scope)
    else:
        stmt = stmt.order_by(*entity_repository._creation_order()).limit(limit + 1)
        if request.cursor:
            created_at, cursor_id = await entity_repository._cursor_tuple(session, request.cursor, scope)
            stmt = stmt.where(tuple_(DataEntityORM.created_at, DataEntityORM.id) > tuple_(created_at, cursor_id))

    result = await session.execute(stmt)
    rows = result.scalars().unique().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = page[-1].id if has_more and page else None
    return entity_repository.entities_from_orms(page), total_count, next_cursor


async def find_one_matching(
    session: AsyncSession, where: QueryNode | None, scope: frozenset[UUID] | None
) -> DataEntity | None:
    """Return the oldest entity matching ``where`` (by ``created_at``, then ``id``), or ``None``.

    Reads every match to pick the oldest, with no count or pagination: cheap for the
    identity filters the ``/entities/ensure`` get-or-create path sends (it must not pay
    for ``execute_entity_query``'s ``_count_entities`` full scan). Raises
    ``QueryTranslationError`` / ``ValueError`` for unsupported filters, exactly
    like the paged query path.
    """
    predicate = _scoped_predicate(where, scope)
    stmt = entity_repository._entity_select()
    if predicate is None:
        stmt = stmt.order_by(*entity_repository._creation_order())
    else:
        # Materialized, so the matches are found first and only they are sorted. Otherwise the planner may
        # walk the created_at index filtering every row: slow on a miss, and under SERIALIZABLE it
        # read-locks far more than the lookup needs.
        matches = (
            select(DataEntityORM.id, DataEntityORM.created_at)
            .where(predicate)
            .cte("matches")
            .prefix_with("MATERIALIZED")
        )
        oldest = select(matches.c.id).order_by(matches.c.created_at, matches.c.id).limit(1).scalar_subquery()
        stmt = stmt.where(DataEntityORM.id == oldest)
    result = await session.execute(stmt.limit(1))
    row = result.scalars().unique().first()
    return entity_repository.entity_from_orm(row) if row is not None else None


async def prepare_query_index_statement(
    session: AsyncSession,
    request: QueryIndexRequest,
    scope: frozenset[UUID] | None,
) -> tuple[int, Any]:
    predicate = _scoped_predicate(request.where, scope)
    total_count = await _count_entities(session, predicate)

    stmt = (
        select(DataEntityORM.id).order_by(*entity_repository._creation_order()).execution_options(stream_results=True)
    )
    if predicate is not None:
        stmt = stmt.where(predicate)

    if request.cursor:
        created_at, cursor_id = await entity_repository._cursor_tuple(session, request.cursor, scope)
        stmt = stmt.where(tuple_(DataEntityORM.created_at, DataEntityORM.id) > tuple_(created_at, cursor_id))

    return total_count, stmt


# ---- aggregate -----------------------------------------------------------


class AggregateNotReturnable(Exception):
    """The aggregation is refused: its answer could exceed ``MAX_DISTINCT_RESPONSE`` values, it ran longer than
    ``AGGREGATE_TIMEOUT_SECONDS``, a returned group has more than ``MAX_DISTINCT_VALUES`` distinct values, or a
    number has more digits than a JSON answer may write."""


_SCALAR_JSON_TYPES = ("string", "number", "boolean")
# Tied to the data-api client's 30 s read timeout: a few seconds under it, so the client is still waiting when the
# 422 comes. Change the two together.
AGGREGATE_TIMEOUT_SECONDS = 25
_QUERY_CANCELED = "57014"


async def execute_aggregate_query(
    session: AsyncSession, request: AggregateRequest, scope: frozenset[UUID] | None
) -> list[AggregateGroup]:
    """The page of groups, then in a second statement the distinct values of its groups alone: a group outside the
    page is scanned and filtered out there, but its values are neither deduplicated nor sorted."""
    group_field, fields = _parse_aggregate_request(request)
    if not session.in_transaction():
        # One snapshot for the page and its distinct values; a transaction that only reads raises no serialization
        # failure at this level. A transaction the caller has begun keeps its own.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    deadline = time.monotonic() + AGGREGATE_TIMEOUT_SECONDS
    compared = {field.key for name, field in fields.items() if request.aggregates[name].op in ("min", "max")}
    schemas = {}
    try:
        if compared:
            lookup = select(MetadataSchemaORM.key, MetadataSchemaORM.schema).where(MetadataSchemaORM.key.in_(compared))
            schemas = dict((await _execute(session, deadline, lookup)).all())
        page_stmt = _aggregate_page(request, group_field, fields, schemas, scope)
        page = (await _execute(session, deadline, page_stmt)).mappings().all()
        lists = {}
        if page and any(spec.op == "distinct" for spec in request.aggregates.values()):
            stmt = _distinct_values(request, group_field, fields, scope, [row["key_text"] for row in page])
            rows = (await _execute(session, deadline, stmt)).all()
            lists = {(key_text, position): values for key_text, position, values in rows}
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _QUERY_CANCELED:
            raise
        # Not a 5xx: the client would resend the same expensive query.
        raise AggregateNotReturnable(
            f"The aggregation took longer than {AGGREGATE_TIMEOUT_SECONDS} s; narrow the query"
        ) from exc

    groups = []
    for row in page:
        aggregates = {}
        for position, (name, spec) in enumerate(request.aggregates.items()):
            if spec.op != "distinct":
                aggregates[name] = _exact_number(name, row[f"a{position}"])
                continue
            values = lists.get((row["key_text"], position), [])
            if len(values) > MAX_DISTINCT_VALUES:
                raise AggregateNotReturnable(
                    f"Aggregate '{name}' has more than {MAX_DISTINCT_VALUES} distinct values in a group; "
                    "narrow the query or use count_distinct"
                )
            aggregates[name] = values
        groups.append(AggregateGroup(key=row["group_key"], aggregates=aggregates))
    return groups


async def _execute(session: AsyncSession, deadline: float, stmt: Select):
    """Runs ``stmt`` with the time left until ``deadline`` as its timeout, planned for its own parameters.

    A cached generic plan, which Postgres may switch to from the sixth run of a statement on a connection, makes
    the page 3x slower and searches the page's keys one by one for every row the second statement reads (11 s
    instead of 0.6 s). Both settings end with the request's transaction, never reaching the pooled connection's
    next user.
    """
    left = max(1, round((deadline - time.monotonic()) * 1000))
    timeout = func.set_config("statement_timeout", str(left), True)
    await session.execute(select(timeout, func.set_config("plan_cache_mode", "force_custom_plan", True)))
    return await session.execute(stmt)


def _exact_number(name: str, value: Any) -> Any:
    """``value`` as JSON writes it: an integer exactly, a fraction as the nearest double, as every stored fraction
    already is one."""
    if not isinstance(value, Decimal):
        return value
    # Python writes no longer integer (4300 digits unless configured otherwise); the answer would fail as a 500.
    if 0 < sys.get_int_max_str_digits() <= value.adjusted():
        raise AggregateNotReturnable(f"Aggregate '{name}' has more digits than a JSON answer may write")
    if value == value.to_integral_value():
        return int(value)
    number = float(value)
    if not math.isfinite(number):
        raise AggregateNotReturnable(f"Aggregate '{name}' is beyond the range of a JSON number with a fraction")
    return number


def _parse_aggregate_request(
    request: AggregateRequest,
) -> tuple[ParsedMetadataField, dict[str, ParsedMetadataField | None]]:
    group_field = _aggregate_path(request.group_by, "group_by")
    fields: dict[str, ParsedMetadataField | None] = {}
    for name, spec in request.aggregates.items():
        if name == "key":
            raise QueryTranslationError("The aggregate name 'key' is reserved: sort.by 'key' sorts by the group key")
        if spec.op == "count":
            if spec.field is not None:
                raise QueryTranslationError(f"Aggregate '{name}': count counts entities and takes no field")
            fields[name] = None
        elif spec.field is None:
            raise QueryTranslationError(f"Aggregate '{name}': {spec.op} needs a field")
        else:
            fields[name] = _aggregate_path(spec.field, f"Aggregate '{name}' field")
    by = request.sort.by if request.sort is not None else "key"
    if by != "key" and by not in request.aggregates:
        raise QueryTranslationError(f"sort.by '{by}' is neither 'key' nor the name of an aggregate")
    if by != "key" and request.aggregates[by].op == "distinct":
        raise QueryTranslationError(
            f"sort.by '{by}' names a distinct aggregate, whose values are found for the returned groups only"
        )
    distincts = sum(spec.op == "distinct" for spec in request.aggregates.values())
    if (values := request.limit * distincts * MAX_DISTINCT_VALUES) > MAX_DISTINCT_RESPONSE:
        raise AggregateNotReturnable(
            f"limit {request.limit} × {distincts} distinct aggregates × {MAX_DISTINCT_VALUES} values each could "
            f"answer {values} values, more than {MAX_DISTINCT_RESPONSE}; lower the limit or the number of distinct "
            "aggregates"
        )
    return group_field, fields


def _aggregate_path(field: str, what: str) -> ParsedMetadataField:
    parsed = _parse_metadata_field(field) if field.startswith("metadata.") else None
    if parsed is None or not parsed.path:
        raise QueryTranslationError(f"{what} must be 'metadata.<key>.<path>', not '{field}'")
    return parsed


def _aggregate_source(
    request: AggregateRequest,
    group_field: ParsedMetadataField,
    fields: dict[str, ParsedMetadataField | None],
    schemas: dict[str, Any],
    scope: frozenset[UUID] | None,
    positions: list[int],
):
    """The readable entities matching ``where`` with a scalar at group_by, each with ``p``: its group key ``p.k``
    and the inputs ``p.v<position>`` of the aggregates at ``positions``. Also the group key's expression.

    ``p`` is a function scan, which the planner cannot fold into the query: above it nothing reads a metadata
    document, so no sort or hash carries a whole one.
    """
    grouped = aliased(MetadataEntryORM)
    stmt = select().select_from(DataEntityORM)
    stmt = stmt.join(grouped, and_(grouped.entity_id == DataEntityORM.id, grouped.key == group_field.key))
    entries = {group_field.key: grouped}
    group_key = _json_path(grouped.data, group_field.path)
    inputs, columns = [array([group_key])], [column("k")]
    for position, (name, spec) in enumerate(request.aggregates.items()):
        if position not in positions:
            continue
        field = fields[name]
        if field.key not in entries:
            # Outer: an entity without this key still counts in its group.
            entries[field.key] = entry = aliased(MetadataEntryORM)
            stmt = stmt.outerjoin(entry, and_(entry.entity_id == DataEntityORM.id, entry.key == field.key))
        numeric = _schema_path_is_numeric(schemas.get(field.key), field.path)
        inputs.append(array([_aggregate_input(spec.op, _json_path(entries[field.key].data, field.path), numeric)]))
        columns.append(column(f"v{position}"))
    p = func.unnest(*inputs).table_valued(*columns).render_derived(name="p").lateral()
    stmt = stmt.join(p, true()).where(func.jsonb_typeof(group_key).in_(_SCALAR_JSON_TYPES))
    predicate = _scoped_predicate(request.where, scope)
    return (stmt if predicate is None else stmt.where(predicate)), p, group_key


def _aggregate_page(
    request: AggregateRequest,
    group_field: ParsedMetadataField,
    fields: dict[str, ParsedMetadataField | None],
    schemas: dict[str, Any],
    scope: frozenset[UUID] | None,
) -> Select:
    positions = [i for i, spec in enumerate(request.aggregates.values()) if spec.op not in ("count", "distinct")]
    stmt, p, _ = _aggregate_source(request, group_field, fields, schemas, scope, positions)
    aggregated = {
        name: _aggregate_column(spec.op, p.c.get(f"v{i}")).label(f"a{i}")
        for i, (name, spec) in enumerate(request.aggregates.items())
        if spec.op != "distinct"
    }
    key = _canonical_json(p.c.k)
    key_order = _code_point_order(p.c.k)
    sort = request.sort or AggregateSort()
    return (
        stmt.add_columns(key.label("group_key"), cast(key, Text).label("key_text"), *aggregated.values())
        # Grouped by the key's sort keys as well, which it determines, so one sort serves grouping and order.
        .group_by(*key_order, p.c.k)
        .order_by(*_aggregate_order(key_order, aggregated.get(sort.by), sort.direction))
        .offset(request.offset)
        .limit(request.limit)
    )


def _aggregate_order(key_order: list, by, direction: str) -> list:
    """Groups by ``by`` (None: by the key's sort keys ``key_order``). The key is unique per group, so as
    tie-break it makes offset pages stable."""
    if by is None:
        return [part.desc() if direction == "desc" else part.asc() for part in key_order]
    return [(by.desc() if direction == "desc" else by.asc()).nulls_last(), *(part.asc() for part in key_order)]


def _code_point_order(value) -> list[ColumnElement[Any]]:
    """Sort keys of a scalar jsonb ``value`` in jsonb's order, strings before numbers before booleans, but with
    strings by code point: jsonb compares them by the database's collation, which differs between Postgres
    images and from what callers sort by."""
    kind = func.jsonb_typeof(value)
    scalar = value.op("#>>", return_type=Text)(literal_column("'{}'"))
    return [
        case((kind == literal("string"), 0), (kind == literal("number"), 1), else_=2),
        case((kind == literal("string"), scalar)).collate("C"),
        case((kind == literal("number"), cast(scalar, Numeric))),
        case((kind == literal("boolean"), cast(scalar, Boolean))),
    ]


def _distinct_values(
    request: AggregateRequest,
    group_field: ParsedMetadataField,
    fields: dict[str, ParsedMetadataField | None],
    scope: frozenset[UUID] | None,
    keys: list[str],
) -> Select:
    """Rows (key text, position, values) of each returned group and distinct aggregate, with the first
    ``MAX_DISTINCT_VALUES`` + 1 values: one past the cap, so an overflow shows."""
    positions = [i for i, spec in enumerate(request.aggregates.values()) if spec.op == "distinct"]
    stmt, p, group_key = _aggregate_source(request, group_field, fields, {}, scope, positions)
    unpivoted = (
        func.unnest(array(positions), array([p.c[f"v{i}"] for i in positions]))
        .table_valued("position", column("value", JSONB))
        .render_derived(name="unpivoted")
        .lateral()
    )
    # As text, so no number is rounded on the way. Planned with the keys at hand the lookup is hashed; a cached
    # generic plan would search them one by one for every row read.
    page_keys = cast(bindparam("page_keys", keys, ARRAY(Text)), ARRAY(JSONB))
    rank = func.row_number().over(
        partition_by=(p.c.k, unpivoted.c.position), order_by=_code_point_order(unpivoted.c.value)
    )
    ranked = (
        stmt.join(unpivoted, true())
        .add_columns(p.c.k, unpivoted.c.position, unpivoted.c.value, rank.label("rank"))
        .where(group_key == any_(page_keys), func.jsonb_typeof(unpivoted.c.value).in_(_SCALAR_JSON_TYPES))
        .group_by(p.c.k, unpivoted.c.position, unpivoted.c.value)
        .subquery("ranked")
    )
    ordered = aggregate_order_by(_canonical_json(ranked.c.value), *_code_point_order(ranked.c.value))
    values = func.jsonb_agg(ordered, type_=JSONB)
    return (
        select(cast(_canonical_json(ranked.c.k), Text), ranked.c.position, values)
        .where(ranked.c.rank <= MAX_DISTINCT_VALUES + 1)
        .group_by(ranked.c.k, ranked.c.position)
    )


def _json_path(json_expr, path: tuple[str, ...]):
    for segment in path:
        json_expr = json_expr[segment]
    return json_expr


def _aggregate_input(op: str, value, numeric: bool) -> ColumnElement[Any]:
    """The value ``op`` aggregates, NULL where there is none it counts."""
    if op == "sum" or (op in ("min", "max") and numeric):
        return case((func.jsonb_typeof(value) == literal("number"), cast(value.astext, Numeric)))
    if op in ("min", "max"):
        # By code point, as the keys are sorted, and not by the database's collation.
        return case((func.jsonb_typeof(value) == literal("string"), value.astext)).collate("C")
    return case((func.jsonb_typeof(value).in_(_SCALAR_JSON_TYPES), value))


def _aggregate_column(op: str, value) -> ColumnElement[Any]:
    if op == "count":
        return func.count()
    if op == "count_distinct":
        return func.count(distinct(value))
    return getattr(func, op)(value)


def _canonical_json(value) -> ColumnElement[Any]:
    """Equal numbers are one jsonb value (1 = 1.0) yet print apart; trimmed, they print alike every time."""
    number = cast(value.op("#>>")(literal_column("'{}'")), Numeric)
    return case((func.jsonb_typeof(value) == literal("number"), func.to_jsonb(func.trim_scale(number))), else_=value)


# ---- generic sort --------------------------------------------------------
# Keyset preserved (never offset): the cursor stays a UUID; the cursor's sort
# value is resolved server-side from that ID so pagination works for any key.

_SORT_NUMERIC_TYPES = {"number", "integer"}


async def _apply_sorted_page(
    session: AsyncSession,
    stmt: Select,
    request: QueryRequest,
    total_count: int,
    limit: int,
    scope: frozenset[UUID] | None,
) -> Select:
    sort = request.sort
    field = (sort.field or "").strip()
    sort_expr = await _resolve_sort_expression(session, sort)

    # Cap only metadata-path sorts: they have no value index and sort the matched
    # set in memory. created_at / id ride their index — cheap at any size.
    if field.startswith("metadata."):
        cap = get_settings().MAX_SORT_RESULT_SIZE
        if total_count > cap:
            raise SortResultTooLarge(
                f"Sorting by '{field}' would order {total_count} rows; the cap is "
                f"{cap}. Narrow the query, or sort by created_at."
            )

    ordered = sort_expr.desc() if sort.direction == "desc" else sort_expr.asc()
    stmt = stmt.order_by(ordered.nulls_last(), DataEntityORM.id.asc()).limit(limit + 1)
    if request.cursor:
        cursor_value = await _resolve_sort_value(session, sort_expr, request.cursor, scope)
        stmt = stmt.where(_keyset_after(sort_expr, sort.direction, cursor_value, request.cursor))
    return stmt


async def _resolve_sort_expression(session: AsyncSession, sort: "SortSpec"):
    """Build the orderable SQL expression for a sort field.

    ``created_at`` / ``id`` are entity columns. A ``metadata.<key>.<path>`` field
    becomes a correlated scalar subquery extracting the value (≤1 row, since
    (entity_id, key) is a unique constraint), cast to the schema-declared type
    (numeric/integer → Numeric so 10 sorts after 9; else text)."""
    field = (sort.field or "").strip()
    if field in ("", "created_at"):
        return DataEntityORM.created_at
    if field == "id":
        return DataEntityORM.id
    if field.startswith("metadata."):
        parsed = _parse_metadata_field(field)
        if not parsed.path:
            raise QueryTranslationError(f"Sort field '{field}' needs a path below the metadata key")
        numeric = await _metadata_sort_is_numeric(session, parsed.key, parsed.path)
        return _metadata_sort_subquery(parsed, numeric)
    raise QueryTranslationError(f"Unsupported sort field '{field}'")


def _metadata_sort_subquery(field: ParsedMetadataField, numeric: bool):
    """Correlated scalar subquery yielding the entity's value at this metadata
    path (≤1 row, since (entity_id, key) is a unique constraint). Numeric paths
    are cast so 10 sorts after 9, and a non-number there sorts last as NULL;
    everything else sorts as text."""
    json_expr = MetadataEntryORM.data
    for segment in field.path:
        json_expr = json_expr[segment]
    text_expr = json_expr.astext
    if numeric:
        value_expr = case((func.jsonb_typeof(json_expr) == literal("number"), cast(text_expr, Numeric)))
    else:
        value_expr = text_expr
    return (
        select(value_expr)
        .where(
            MetadataEntryORM.entity_id == DataEntityORM.id,
            MetadataEntryORM.key == field.key,
        )
        .scalar_subquery()
    )


async def _metadata_sort_is_numeric(session: AsyncSession, key: str, path: tuple[str, ...]) -> bool:
    result = await session.execute(select(MetadataSchemaORM.schema).where(MetadataSchemaORM.key == key))
    return _schema_path_is_numeric(result.scalar_one_or_none(), path)


def _schema_path_is_numeric(schema: Any, path: tuple[str, ...]) -> bool:
    """True when the registered schema declares this path number/integer.

    Falls back to False (text sort) for a permissive/unknown schema."""
    node = schema
    for segment in path:
        if not isinstance(node, dict):
            return False
        node = node.get("properties", {}).get(segment)
    declared = node.get("type") if isinstance(node, dict) else None
    if isinstance(declared, list):
        # Same rule as the field hints in metadata.py: the first non-null type.
        declared = next((t for t in declared if t != "null"), None)
    return declared in _SORT_NUMERIC_TYPES


def _keyset_after(sort_expr, direction: str, cursor_value: Any, cursor_id: UUID) -> ColumnElement[bool]:
    """Rows strictly after (cursor_value, cursor_id) in the sort order.

    Ordering is ``sort_expr <dir> NULLS LAST, id ASC``. NULLs sort after every
    non-null value, so once the cursor lands in the NULL tail we page within it
    by id."""
    id_col = DataEntityORM.id
    if cursor_value is None:
        return and_(sort_expr.is_(None), id_col > cursor_id)
    primary = sort_expr < cursor_value if direction == "desc" else sort_expr > cursor_value
    return or_(
        primary,
        sort_expr.is_(None),
        and_(sort_expr == cursor_value, id_col > cursor_id),
    )


async def _resolve_sort_value(session: AsyncSession, sort_expr, cursor_id: UUID, scope: frozenset[UUID] | None) -> Any:
    result = await session.execute(restrict(select(sort_expr).where(DataEntityORM.id == cursor_id), scope))
    row = result.one_or_none()
    if row is None:
        raise ValueError("Cursor ID not found")
    return row[0]


async def _count_entities(session: AsyncSession, predicate: ColumnElement[bool] | None) -> int:
    stmt = select(func.count(DataEntityORM.id))
    if predicate is not None:
        stmt = stmt.where(predicate)
    result = await session.execute(stmt)
    scalar = result.scalar_one()
    return int(scalar or 0)


def _scoped_predicate(where: QueryNode | None, scope: frozenset[UUID] | None) -> ColumnElement[bool] | None:
    predicate = _build_query_predicate(where, scope)
    if scope is None:
        return predicate
    scoped = in_scope(DataEntityORM.id, scope)
    return scoped if predicate is None else and_(predicate, scoped)


def _build_query_predicate(node: QueryNode | None, scope: frozenset[UUID] | None) -> ColumnElement[bool] | None:
    if node is None:
        return None
    if isinstance(node, FilterNode):
        return _build_filter_predicate(node, scope)
    return _build_group_predicate(node, scope)


def _build_group_predicate(node: GroupNode, scope: frozenset[UUID] | None) -> ColumnElement[bool] | None:
    clauses = [clause for child in node.children if (clause := _build_query_predicate(child, scope)) is not None]
    if not clauses:
        return None
    if node.op == "and":
        return and_(*clauses)
    return or_(*clauses)


_MAX_GRAPH_TRAVERSAL_DEPTH = 32

_LINK_OPS = {
    QueryOp.HAS_OUTGOING_LINK,
    QueryOp.HAS_INCOMING_LINK,
    QueryOp.DESCENDANT_OF,
    QueryOp.ANCESTOR_OF,
    QueryOp.NO_INCOMING_LINK,
}


def _build_filter_predicate(node: FilterNode, scope: frozenset[UUID] | None) -> ColumnElement[bool]:
    field = (node.field or "").strip()
    # Refused, not ignored: an ignored flag would silently answer the case-sensitive question.
    if node.ignore_case and (node.op not in _CASE_OPS or not field.startswith("metadata.")):
        raise QueryTranslationError(f"ignore_case has no meaning for operator '{node.op.value}' on field '{field}'")
    if node.op in _LINK_OPS:
        return _build_link_predicate(node.op, node.value, scope)
    # str() would turn a list, number or boolean into a pattern nobody typed.
    if node.op is QueryOp.MATCHES and not isinstance(node.value, str):
        raise QueryTranslationError(f"Operator 'matches' on field '{field}' takes a text pattern")
    if field == "id":
        return _build_id_predicate(node.op, node.value)
    if field == "alternative_identifiers":
        return _build_identifier_predicate(node.op, node.value)
    if field.startswith("metadata."):
        parsed = _parse_metadata_field(field)
        return _build_metadata_predicate(parsed, node.op, node.value, node.ignore_case)
    raise QueryTranslationError(f"Unsupported query field '{field}'")


def _build_link_predicate(op: QueryOp, value: Any, scope: frozenset[UUID] | None) -> ColumnElement[bool]:
    if op is QueryOp.NO_INCOMING_LINK:
        link_type = _coerce_link_type(value)
        stmt = select(1).where(
            EntityLinkORM.target_id == DataEntityORM.id,
            EntityLinkORM.link_type == link_type,
        )
        return ~exists(stmt)

    entity_id, link_type = _coerce_link_value(value)
    if op is QueryOp.HAS_OUTGOING_LINK:
        stmt = select(1).where(
            EntityLinkORM.source_id == DataEntityORM.id,
            EntityLinkORM.target_id == entity_id,
            EntityLinkORM.link_type == link_type,
        )
        return exists(stmt)
    if op is QueryOp.HAS_INCOMING_LINK:
        stmt = select(1).where(
            EntityLinkORM.target_id == DataEntityORM.id,
            EntityLinkORM.source_id == entity_id,
            EntityLinkORM.link_type == link_type,
        )
        return exists(stmt)
    if op is QueryOp.DESCENDANT_OF:
        cte = _build_traversal_cte(entity_id, link_type, scope, forward=True)
        return DataEntityORM.id.in_(select(cte.c.id))
    if op is QueryOp.ANCESTOR_OF:
        cte = _build_traversal_cte(entity_id, link_type, scope, forward=False)
        return DataEntityORM.id.in_(select(cte.c.id))
    raise QueryTranslationError(f"Unsupported link operator '{op}'")


def _build_traversal_cte(anchor_id: UUID, link_type: str, scope: frozenset[UUID] | None, *, forward: bool):
    """Recursive CTE of every node reachable from anchor via typed edges.

    forward=True walks outgoing edges (descendants); False walks incoming
    edges (ancestors). Bounded by _MAX_GRAPH_TRAVERSAL_DEPTH to fail loud
    on cycles in non-`contains` link types. Every step lands on an entity in
    ``scope``: a path through an unreadable one would reveal its links.
    """
    out_col = EntityLinkORM.target_id if forward else EntityLinkORM.source_id
    join_col = EntityLinkORM.source_id if forward else EntityLinkORM.target_id
    readable = [] if scope is None else [in_scope(out_col, scope)]

    anchor = (
        select(
            out_col.label("id"),
            literal(1).label("depth"),
        )
        .where(
            join_col == anchor_id,
            EntityLinkORM.link_type == link_type,
            *readable,
        )
        # Anonymous: two traversal filters in one query would collide on a fixed name.
        .cte(recursive=True)
    )
    recursive_part = (
        select(
            out_col.label("id"),
            (anchor.c.depth + 1).label("depth"),
        )
        .join(anchor, join_col == anchor.c.id)
        .where(
            EntityLinkORM.link_type == link_type,
            anchor.c.depth < _MAX_GRAPH_TRAVERSAL_DEPTH,
            *readable,
        )
    )
    # UNION (deduplicated) so diamond DAGs don't yield the same node multiple
    # times and the cap counts unique visits.
    return anchor.union(recursive_part)


def _coerce_link_value(value: Any) -> tuple[UUID, str]:
    if not isinstance(value, dict):
        raise QueryTranslationError("Link traversal operators require an object value with 'entity_id' and 'link_type'")
    if "entity_id" not in value or "link_type" not in value:
        raise QueryTranslationError("Link traversal operators require both 'entity_id' and 'link_type'")
    return _coerce_uuid(value["entity_id"]), _coerce_link_type(value["link_type"])


def _coerce_link_type(value: Any) -> str:
    if isinstance(value, dict):
        if "link_type" not in value:
            raise QueryTranslationError("Link operator value must include 'link_type'")
        value = value["link_type"]
    if not isinstance(value, str):
        raise QueryTranslationError("link_type must be a string")
    token = value.strip().lower()
    if not token:
        raise QueryTranslationError("link_type must not be empty")
    return token


def _build_id_predicate(op: QueryOp, value: Any) -> ColumnElement[bool]:
    column = DataEntityORM.id
    if op is QueryOp.EQ:
        return column == _coerce_uuid(value)
    if op is QueryOp.LT:
        return column < _coerce_uuid(value)
    if op is QueryOp.LTE:
        return column <= _coerce_uuid(value)
    if op is QueryOp.GT:
        return column > _coerce_uuid(value)
    if op is QueryOp.GTE:
        return column >= _coerce_uuid(value)
    if op is QueryOp.IN:
        uuids = _coerce_uuid_list(value)
        if not uuids:
            return false()
        return column.in_(uuids)
    if op is QueryOp.NOT_IN:
        uuids = _coerce_uuid_list(value)
        if not uuids:
            return true()
        return ~column.in_(uuids)

    text_column = cast(column, Text)
    token = _string_value(value)
    if op in _TEXT_OPS:
        return _text_match(text_column, token, op)
    raise QueryTranslationError(f"Operator '{op}' is not supported for field 'id'")


def _build_identifier_predicate(op: QueryOp, value: Any) -> ColumnElement[bool]:
    if op is not QueryOp.CONTAINS:
        raise QueryTranslationError(f"Operator '{op.value}' is not supported for field 'alternative_identifiers'")
    tokens = [value] if isinstance(value, str) else value
    # No coercion: a null value matching nothing would make ensure create on every call.
    if not isinstance(tokens, list) or not all(isinstance(token, str) and "\x00" not in token for token in tokens):
        raise QueryTranslationError("Field 'alternative_identifiers' takes a string or a list of strings without NUL")
    if not tokens:
        return false()
    # Unique identifiers leave `&&` without element statistics, so the planner guesses
    # 0.5% of rows match and prefers walking the created_at index past every row. As an
    # InitPlan the lookup always runs on the GIN.
    carriers = aliased(DataEntityORM)
    matching = select(carriers.id).where(carriers.alternative_identifiers.overlap(tokens))
    return DataEntityORM.id == any_(func.array(matching.scalar_subquery()))


def _build_metadata_predicate(
    field: ParsedMetadataField, op: QueryOp, value: Any, ignore_case: bool = False
) -> ColumnElement[bool]:
    metadata_alias = aliased(MetadataEntryORM)
    if op is QueryOp.HAS_KEY:
        if field.path:
            raise QueryTranslationError(
                f"has_key tests the metadata key '{field.key}' only; use field 'metadata.{field.key}'"
            )
        return exists(
            select(1).where(
                metadata_alias.entity_id == DataEntityORM.id,
                metadata_alias.key == field.key,
            )
        )
    # Only eq/in/not_in compare the whole entry; the rest need a JSON value at a path.
    if not field.path and op not in {QueryOp.EQ, QueryOp.IN, QueryOp.NOT_IN}:
        raise QueryTranslationError(f"Operator '{op.value}' needs a path below the metadata key '{field.key}'")
    # A whole entry is an object, never text.
    if not field.path and ignore_case:
        raise QueryTranslationError(f"ignore_case needs a path below the metadata key '{field.key}'")
    stmt = select(1).where(
        metadata_alias.entity_id == DataEntityORM.id,
        metadata_alias.key == field.key,
    )
    json_expr = metadata_alias.data
    for segment in field.path:
        json_expr = json_expr[segment]
    comparison = _apply_metadata_operator(json_expr, op, value, ignore_case)
    stmt = stmt.where(comparison)
    return exists(stmt)


def _apply_metadata_operator(json_expr, op: QueryOp, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    if op is QueryOp.EQ:
        return _metadata_eq_expr(json_expr, value, ignore_case)
    if op is QueryOp.IN:
        return _metadata_in_expr(json_expr, value, ignore_case)
    if op is QueryOp.NOT_IN:
        return _metadata_not_in_expr(json_expr, value, ignore_case)
    if op in {QueryOp.LT, QueryOp.LTE, QueryOp.GT, QueryOp.GTE}:
        return _metadata_comparison_expr(json_expr, op, value)
    if op is QueryOp.CONTAINS:
        return _metadata_contains_expr(json_expr, value, ignore_case)
    if op is QueryOp.NOT_CONTAINS:
        return _metadata_not_contains_expr(json_expr, value, ignore_case)
    if op in {QueryOp.STARTS_WITH, QueryOp.ENDS_WITH, QueryOp.MATCHES}:
        return _metadata_string_match_expr(json_expr, op, value, ignore_case)
    raise QueryTranslationError(f"Operator '{op}' is not supported for metadata filters")


def _metadata_eq_expr(json_expr, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    if value is None:
        return json_expr.is_(None)
    if ignore_case and isinstance(value, str):
        return _equal_ignoring_case(json_expr, value)
    return json_expr == _json_literal(value)


def _metadata_in_expr(json_expr, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    items = _sequence_from_value(value)
    if not items:
        return false()
    return or_(*_metadata_in_clauses(json_expr, items, ignore_case))


def _metadata_not_in_expr(json_expr, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    items = _sequence_from_value(value)
    if not items:
        return true()
    return ~or_(*_metadata_in_clauses(json_expr, items, ignore_case))


def _metadata_in_clauses(json_expr, items: list[Any], ignore_case: bool) -> list[ColumnElement[bool]]:
    """Clauses whose OR is "the value at ``json_expr`` is one of ``items``".

    The members compared exactly are one array: one equality per member read the value once per member and
    compared them one by one, 1000 members taking 8 s in a 100k-entity project where the array takes 0.25 s.
    The array is one bound parameter of JSON texts, so no member is spliced into the SQL.
    """
    folded = [item for item in items if ignore_case and isinstance(item, str)]
    exact = [_normalize_json_value(i) for i in items if i is not None and not (ignore_case and isinstance(i, str))]
    clauses = [_equal_ignoring_case(json_expr, item) for item in folded]
    if exact:
        members = literal([json.dumps(item) for item in exact], ARRAY(Text))
        clauses.append(json_expr == any_(cast(members, ARRAY(JSONB))))
    if any(item is None for item in items):
        clauses.append(json_expr.is_(None))
    return clauses


def _equal_ignoring_case(json_expr, token: str) -> ColumnElement[bool]:
    """The value at ``json_expr`` is a string equal to ``token`` but for case."""
    return and_(
        func.jsonb_typeof(json_expr) == literal("string"),
        func.lower(json_expr.astext) == func.lower(literal(token)),
    )


def _element_equal_ignoring_case(json_expr, token: str) -> ColumnElement[bool]:
    """The list at ``json_expr`` has a string element equal to ``token`` but for case."""
    # Not a list, it has no elements: jsonb_array_elements would raise rather than yield none.
    elements = case((func.jsonb_typeof(json_expr) == literal("array"), json_expr), else_=literal([], JSONB))
    element = func.jsonb_array_elements(elements).table_valued(column("value", JSONB)).render_derived()
    text_of = element.c.value.op("#>>")(literal_column("'{}'"))
    return exists(
        select(1)
        .select_from(element)
        .where(
            func.jsonb_typeof(element.c.value) == literal("string"), func.lower(text_of) == func.lower(literal(token))
        )
    )


def _metadata_comparison_expr(json_expr, op: QueryOp, value: Any) -> ColumnElement[bool]:
    if isinstance(value, bool):
        guard = func.jsonb_typeof(json_expr) == literal("boolean")
        numeric_expr = cast(cast(cast(json_expr.astext, Boolean), Integer), Numeric)
        target = 1.0 if value else 0.0
        return and_(guard, _numeric_compare(numeric_expr, target, op))

    if isinstance(value, (int, float)):
        numeric_expr = cast(json_expr.astext, Numeric)
        guard = func.jsonb_typeof(json_expr) == literal("number")
        # No float(): it overflows past 1e308 and rounds integers past 2**53.
        return and_(guard, _numeric_compare(numeric_expr, value, op))

    if isinstance(value, str):
        guard = func.jsonb_typeof(json_expr) == literal("string")
        text_expr = json_expr.astext
        return and_(
            guard,
            _string_compare(text_expr, value, op),
        )
    raise QueryTranslationError("Comparison operators require numeric or string values for metadata fields")


def _metadata_contains_expr(json_expr, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    tokens = _sequence_from_value(value)
    if not tokens:
        return false()
    clauses: list[ColumnElement[bool]] = []
    for token in tokens:
        normalized = _normalize_json_value(token)
        folded = ignore_case and isinstance(token, str)
        array_clause = and_(
            func.jsonb_typeof(json_expr) == literal("array"),
            _element_equal_ignoring_case(json_expr, token)
            if folded
            else json_expr.contains(_json_literal([normalized])),
        )
        string_clause = and_(
            func.jsonb_typeof(json_expr) == literal("string"),
            _text_match(json_expr.astext, str(normalized), QueryOp.CONTAINS, folded),
        )
        clauses.append(or_(array_clause, string_clause))
    return or_(*clauses)


def _metadata_not_contains_expr(json_expr, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    tokens = _sequence_from_value(value)
    if not tokens:
        return true()
    clauses: list[ColumnElement[bool]] = []
    for token in tokens:
        normalized = _normalize_json_value(token)
        folded = ignore_case and isinstance(token, str)
        array_clause = and_(
            func.jsonb_typeof(json_expr) == literal("array"),
            ~_element_equal_ignoring_case(json_expr, token)
            if folded
            else ~json_expr.contains(_json_literal([normalized])),
        )
        string_clause = and_(
            func.jsonb_typeof(json_expr) == literal("string"),
            _text_match(json_expr.astext, str(normalized), QueryOp.NOT_CONTAINS, folded),
        )
        clauses.append(or_(array_clause, string_clause))
    return and_(*clauses)


def _metadata_string_match_expr(json_expr, op: QueryOp, value: Any, ignore_case: bool = False) -> ColumnElement[bool]:
    token = _string_value(value)
    guard = func.jsonb_typeof(json_expr) == literal("string")
    return and_(guard, _text_match(json_expr.astext, token, op, ignore_case and isinstance(value, str)))


_TEXT_OPS = {QueryOp.CONTAINS, QueryOp.NOT_CONTAINS, QueryOp.STARTS_WITH, QueryOp.ENDS_WITH, QueryOp.MATCHES}
_CASE_OPS = {QueryOp.EQ, QueryOp.IN, QueryOp.NOT_IN, *_TEXT_OPS}
# A `matches` pattern: `*` is any run of characters, `\*` / `\\` a literal star / backslash.
_PATTERN_TOKEN = re.compile(r"\\([*\\])|\*|[%_/]")


def _text_match(expr: ColumnElement[Any], value: str, op: QueryOp, ignore_case: bool = False) -> ColumnElement[bool]:
    # The literal operators are patterns with every `\` and `*` escaped. `/` is the LIKE escape
    # because its SQL literal, unlike a backslash, does not depend on standard_conforming_strings.
    if op is not QueryOp.MATCHES:
        value = value.replace("\\", "\\\\").replace("*", "\\*")
        value = ("" if op is QueryOp.STARTS_WITH else "*") + value + ("" if op is QueryOp.ENDS_WITH else "*")
    pattern = _PATTERN_TOKEN.sub(lambda m: m[1] or ("%" if m[0] == "*" else "/" + m[0]), value)
    if ignore_case:
        # lower() leaves the pattern's `%`, `_` and `/` as they are.
        match = func.lower(expr).like(func.lower(literal(pattern)), escape="/")
    else:
        match = expr.like(pattern, escape="/")
    return ~match if op is QueryOp.NOT_CONTAINS else match


def _parse_metadata_field(field: str) -> ParsedMetadataField:
    parts = field.split(".")
    if len(parts) < 2 or not parts[1]:
        raise QueryTranslationError("Metadata filters must specify a metadata key")
    key = parts[1]
    path = tuple(segment for segment in parts[2:] if segment)
    # Stored JSON is at most 100 levels deep; a longer path matches nothing and overflows the SQL compiler. Every
    # route naming a metadata path parses it here: the filters of /entities/query, /query/index, /ensure and
    # /query/aggregate, the sort field of /entities/query, and the group_by and fields of /query/aggregate.
    if len(path) > 100:
        raise QueryTranslationError("A metadata path is at most 100 levels deep")
    return ParsedMetadataField(key=key, path=path)


def _coerce_uuid(value: Any) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as exc:
            raise QueryTranslationError("Invalid UUID value in query filter") from exc
    raise QueryTranslationError("ID filters require UUID values")


def _coerce_uuid_list(value: Any) -> list[UUID]:
    return [_coerce_uuid(item) for item in _sequence_from_value(value)]


def _numeric_compare(expr: ColumnElement[Any], target: float, op: QueryOp) -> ColumnElement[bool]:
    # Bound as numeric, as written: an int as bigint would fail past 2**63, and a float would bind its
    # binary expansion (0.1000000000000000055...), missing a stored 0.1. repr() is the shortest exact form.
    target = literal(Decimal(repr(target)) if isinstance(target, float) else target, Numeric)
    if op is QueryOp.LT:
        return expr < target
    if op is QueryOp.LTE:
        return expr <= target
    if op is QueryOp.GT:
        return expr > target
    if op is QueryOp.GTE:
        return expr >= target
    raise QueryTranslationError("Unsupported numeric comparison operator")


def _string_compare(expr: ColumnElement[Any], target: str, op: QueryOp) -> ColumnElement[bool]:
    if op is QueryOp.LT:
        return expr < target
    if op is QueryOp.LTE:
        return expr <= target
    if op is QueryOp.GT:
        return expr > target
    if op is QueryOp.GTE:
        return expr >= target
    raise QueryTranslationError("Unsupported string comparison operator")


def _sequence_from_value(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _json_literal(value: Any):
    normalized = _normalize_json_value(value)
    return literal(normalized, type_=JSONB)


def _normalize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_json_value(v) for v in value]
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _string_value(value: Any) -> str:
    if value is None:
        raise QueryTranslationError("String comparison requires a non-null value")
    return str(value)
