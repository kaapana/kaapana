import re

import pytest
from app.models.query import AggregateRequest
from app.services.entity_query import (
    AggregateNotReturnable,
    QueryTranslationError,
    _aggregate_page,
    _distinct_values,
    _parse_aggregate_request,
)
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

DEEP = "metadata.series." + ".".join(["a"] * 101)


def _request(**body) -> AggregateRequest:
    return AggregateRequest.model_validate({"group_by": "metadata.series.study", **body})


def _sql(request: AggregateRequest) -> str:
    group_field, fields = _parse_aggregate_request(request)
    stmt = _aggregate_page(request, group_field, fields, {}, None)
    return str(stmt.compile(dialect=postgresql.dialect())).lower()


@pytest.mark.parametrize(
    "body, detail",
    [
        ({"group_by": "id"}, "group_by must be 'metadata.<key>.<path>', not 'id'"),
        ({"group_by": "metadata.series"}, "group_by must be 'metadata.<key>.<path>', not 'metadata.series'"),
        ({"group_by": DEEP}, "A metadata path is at most 100 levels deep"),
        ({"aggregates": {"n": {"op": "count", "field": "metadata.series.n"}}}, "count counts entities"),
        ({"aggregates": {"n": {"op": "sum"}}}, "Aggregate 'n': sum needs a field"),
        ({"aggregates": {"n": {"op": "max", "field": "created_at"}}}, "Aggregate 'n' field must be"),
        ({"aggregates": {"n": {"op": "max", "field": "metadata.series"}}}, "Aggregate 'n' field must be"),
        ({"aggregates": {"n": {"op": "max", "field": DEEP}}}, "A metadata path is at most 100 levels deep"),
        ({"aggregates": {"key": {"op": "count"}}}, "The aggregate name 'key' is reserved"),
        ({"aggregates": {"n": {"op": "count"}}, "sort": {"by": "m"}}, "sort.by 'm' is neither"),
        (
            {"aggregates": {"m": {"op": "distinct", "field": "metadata.series.m"}}, "sort": {"by": "m"}},
            "sort.by 'm' names a distinct aggregate",
        ),
    ],
)
def test_requests_that_cannot_be_translated_are_refused(body: dict, detail: str) -> None:
    with pytest.raises(QueryTranslationError, match=re.escape(detail)):
        _parse_aggregate_request(_request(**body))


def test_a_path_100_levels_deep_compiles() -> None:
    _sql(_request(group_by="metadata.series." + ".".join(["a"] * 100)))


@pytest.mark.parametrize(
    "body",
    [
        {"limit": 0},
        {"limit": 1001},
        {"offset": -1},
        {"offset": 2**31},
        {"aggregates": {str(i): {"op": "count"} for i in range(33)}},
        {"aggregates": {"n": {"op": "avg", "field": "metadata.series.n"}}},
        {"sort": {"by": "key", "direction": "up"}},
    ],
    ids=["limit-0", "limit-1001", "negative-offset", "offset-past-int4", "33-aggregates", "unknown-op", "direction"],
)
def test_out_of_bounds_requests_fail_validation(body: dict) -> None:
    with pytest.raises(ValidationError):
        _request(**body)


def _distincts(count: int) -> dict:
    return {f"d{i}": {"op": "distinct", "field": f"metadata.series.f{i}"} for i in range(count)}


@pytest.mark.parametrize("limit, distincts", [(1000, 1), (500, 2), (31, 32), (1000, 0)])
def test_answers_of_at_most_a_million_distinct_values_pass(limit: int, distincts: int) -> None:
    aggregates = _distincts(distincts) or {f"s{i}": {"op": "sum", "field": "metadata.series.n"} for i in range(32)}
    _parse_aggregate_request(_request(limit=limit, aggregates=aggregates))


def test_a_larger_possible_answer_is_refused_naming_its_factors() -> None:
    detail = (
        "limit 1000 × 2 distinct aggregates × 1000 values each could answer 2000000 values, more than 1000000; "
        "lower the limit or the number of distinct aggregates"
    )
    with pytest.raises(AggregateNotReturnable, match=re.escape(detail)):
        _parse_aggregate_request(_request(limit=1000, aggregates=_distincts(2)))


def test_each_other_metadata_key_is_joined_once_and_outer() -> None:
    request = _request(
        aggregates={
            "n": {"op": "count"},
            "last": {"op": "max", "field": "metadata.series.date"},
            "size": {"op": "sum", "field": "metadata.files.size"},
            "files": {"op": "count_distinct", "field": "metadata.files.name"},
        }
    )
    sql = _sql(request)
    assert sql.count("join metadata_entries") == 2
    assert sql.count("left outer join metadata_entries") == 1


def test_a_sort_by_aggregate_falls_back_to_the_key() -> None:
    request = _request(aggregates={"n": {"op": "count"}}, sort={"by": "n", "direction": "desc"})
    order = _sql(request).split("order by")[1]
    assert order.startswith(" a0 desc nulls last, case when")
    assert 'end collate "c" asc' in order


# Whatever the database's collation, text is ordered by code point: the test database's may itself be C.
def test_the_page_orders_keys_and_compares_text_by_code_point() -> None:
    request = _request(aggregates={"last": {"op": "max", "field": "metadata.series.description"}})
    sql = _sql(request)
    group_by, order_by = sql.split("group by")[1].split("order by")
    assert "#>> '{}' end collate \"c\"" in group_by and "#>> '{}' end collate \"c\" asc" in order_by
    # The text max's input, so the max and a sort by it go by code point.
    assert '->> %(data_2)s) end collate "c"]' in sql


def test_distinct_values_are_ordered_and_capped_by_code_point() -> None:
    request = _request(aggregates={"m": {"op": "distinct", "field": "metadata.series.modality"}})
    group_field, fields = _parse_aggregate_request(request)
    stmt = _distinct_values(request, group_field, fields, None, ['"a"'])
    sql = str(stmt.compile(dialect=postgresql.dialect())).lower()
    assert sql.count('end collate "c"') == 2  # the row_number ranking and the jsonb_agg order
