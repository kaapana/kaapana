import pytest
from app.models.query import FilterNode, QueryOp
from app.services.entity_query import QueryTranslationError, _build_filter_predicate, _text_match
from sqlalchemy import column
from sqlalchemy.dialects import postgresql


def _compiled(clause) -> tuple[str, list]:
    compiled = clause.compile(dialect=postgresql.dialect())
    return str(compiled), list(compiled.params.values())


@pytest.mark.parametrize(
    "op, value, pattern",
    [
        (QueryOp.CONTAINS, "data_api", "%data/_api%"),
        (QueryOp.CONTAINS, "100%", "%100/%%"),
        (QueryOp.CONTAINS, "a/b", "%a//b%"),
        (QueryOp.CONTAINS, "C:\\data", "%C:\\data%"),
        (QueryOp.CONTAINS, "\\", "%\\%"),
        (QueryOp.CONTAINS, "T2*", "%T2*%"),
        (QueryOp.CONTAINS, "T2\\*", "%T2\\*%"),
        (QueryOp.CONTAINS, "", "%%"),
        (QueryOp.NOT_CONTAINS, "*", "%*%"),
        (QueryOp.STARTS_WITH, "%", "/%%"),
        (QueryOp.STARTS_WITH, "a*b", "a*b%"),
        (QueryOp.ENDS_WITH, "_", "%/_"),
        (QueryOp.ENDS_WITH, "a\\", "%a\\"),
        (QueryOp.ENDS_WITH, "\\\\", "%\\\\"),
        (QueryOp.MATCHES, "T2*", "T2%"),
        (QueryOp.MATCHES, "*T2*", "%T2%"),
        (QueryOp.MATCHES, "T2\\*", "T2*"),
        (QueryOp.MATCHES, "C:\\data*", "C:\\data%"),
        (QueryOp.MATCHES, "C:\\\\data", "C:\\data"),
        (QueryOp.MATCHES, "\\\\*", "\\%"),
        (QueryOp.MATCHES, "\\\\\\*", "\\*"),
        (QueryOp.MATCHES, "\\%", "\\/%"),
        (QueryOp.MATCHES, "a\\", "a\\"),
        (QueryOp.MATCHES, "100%_/", "100/%/_//"),
        (QueryOp.MATCHES, "", ""),
        (QueryOp.MATCHES, "*", "%"),
        (QueryOp.MATCHES, "a**b", "a%%b"),
    ],
)
def test_text_operators_bind_one_escaped_like_pattern(op: QueryOp, value: str, pattern: str) -> None:
    sql, params = _compiled(_text_match(column("t"), value, op))
    assert params == [pattern]
    like = "NOT LIKE" if op is QueryOp.NOT_CONTAINS else "LIKE"
    assert sql == f"t {like} %(t_1)s ESCAPE '/'"


@pytest.mark.parametrize("field", ["id", "storage.type", "metadata.k.text"])
@pytest.mark.parametrize("op", ["starts_with", "ends_with", "matches"])
def test_every_text_field_binds_the_pattern(field: str, op: str) -> None:
    sql, params = _compiled(_build_filter_predicate(FilterNode(field=field, op=op, value="a_b")))
    assert "ESCAPE '/'" in sql
    assert "a_b" not in sql
    assert any(isinstance(p, str) and "a/_b" in p for p in params)


@pytest.mark.parametrize(
    "field, message",
    [
        ("alternative_identifiers", "not supported for field 'alternative_identifiers'"),
        ("metadata.k", "needs a path below the metadata key 'k'"),
    ],
)
def test_matches_is_rejected_where_no_text_is_compared(field: str, message: str) -> None:
    with pytest.raises(QueryTranslationError, match=message):
        _build_filter_predicate(FilterNode(field=field, op="matches", value="a*"))


@pytest.mark.parametrize("field", ["id", "storage.type", "metadata.k.text"])
@pytest.mark.parametrize("value", [True, 5, ["a*"], {"a": "b"}, None])
def test_matches_takes_only_a_text_pattern(field: str, value: object) -> None:
    with pytest.raises(QueryTranslationError, match=f"Operator 'matches' on field '{field}' takes a text pattern"):
        _build_filter_predicate(FilterNode(field=field, op="matches", value=value))


def test_matches_on_storage_any_matches_nothing_like_the_other_text_operators() -> None:
    sql, _ = _compiled(_build_filter_predicate(FilterNode(field="storage.any", op="matches", value="*")))
    assert sql == "false"
