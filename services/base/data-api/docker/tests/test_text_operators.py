import pytest
from app.db.models import DataEntityORM
from app.models.query import FilterNode, QueryOp
from app.services.entity_query import QueryTranslationError, _build_filter_predicate, _text_match
from sqlalchemy import column, select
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


@pytest.mark.parametrize("field", ["id", "metadata.k.text"])
@pytest.mark.parametrize("op", ["starts_with", "ends_with", "matches"])
def test_every_text_field_binds_the_pattern(field: str, op: str) -> None:
    sql, params = _compiled(_build_filter_predicate(FilterNode(field=field, op=op, value="a_b"), None))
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
        _build_filter_predicate(FilterNode(field=field, op="matches", value="a*"), None)


@pytest.mark.parametrize("field", ["id", "metadata.k.text"])
@pytest.mark.parametrize("value", [True, 5, ["a*"], {"a": "b"}, None])
def test_matches_takes_only_a_text_pattern(field: str, value: object) -> None:
    with pytest.raises(QueryTranslationError, match=f"Operator 'matches' on field '{field}' takes a text pattern"):
        _build_filter_predicate(FilterNode(field=field, op="matches", value=value), None)


# ---- ignore_case ----------------------------------------------------------------------------------------------

_ENTRY = (
    "SELECT data_entities.id \nFROM data_entities \nWHERE EXISTS (SELECT 1 \nFROM metadata_entries AS metadata_entries_1 "
    "\nWHERE metadata_entries_1.entity_id = data_entities.id AND metadata_entries_1.key = %(key_1)s AND "
)
_TYPED = "jsonb_typeof((metadata_entries_1.data -> %(data_1)s)) = %(param_{})s AND "


@pytest.mark.parametrize(
    "op, value, condition, params",
    [
        ("eq", "Doe^Jane", "(metadata_entries_1.data -> %(data_1)s) = %(param_1)s::JSONB)", ["Doe^Jane"]),
        (
            "contains",
            "doe",
            "("
            + _TYPED.format(1)
            + "((metadata_entries_1.data -> %(data_1)s) @> %(param_2)s::JSONB) OR "
            + _TYPED.format(3)
            + "(metadata_entries_1.data ->> %(data_1)s) LIKE %(param_4)s ESCAPE '/'))",
            ["array", ["doe"], "string", "%doe%"],
        ),
        (
            "matches",
            "*d\\*e*",
            _TYPED.format(1) + "(metadata_entries_1.data ->> %(data_1)s) LIKE %(param_2)s ESCAPE '/')",
            ["string", "%d*e%"],
        ),
    ],
)
@pytest.mark.parametrize("flag", [{}, {"ignore_case": False}], ids=["omitted", "false"])
def test_without_ignore_case_the_sql_is_as_before(op: str, value: str, condition: str, params: list, flag) -> None:
    # Pinned as compiled before ignore_case existed, so no existing request changes or slows.
    node = FilterNode(field="metadata.patient.name", op=op, value=value, **flag)
    compiled = select(DataEntityORM.id).where(_build_filter_predicate(node, None)).compile(dialect=postgresql.dialect())
    assert str(compiled) == _ENTRY + condition
    assert list(compiled.params.values()) == ["patient", "name", *params]


@pytest.mark.parametrize(
    "field, op, value, message",
    [
        ("metadata.k.name", "lt", "D", "no meaning for operator 'lt' on field 'metadata.k.name'"),
        ("metadata.k.name", "gte", "D", "no meaning for operator 'gte'"),
        ("metadata.k", "has_key", None, "no meaning for operator 'has_key'"),
        (
            "links",
            "descendant_of",
            {"entity_id": "00000000-0000-4000-8000-000000000001", "link_type": "contains"},
            "descendant_of",
        ),
        ("links", "no_incoming_link", "contains", "no meaning for operator 'no_incoming_link'"),
        ("id", "contains", "abc", "no meaning for operator 'contains' on field 'id'"),
        ("alternative_identifiers", "contains", "x", "on field 'alternative_identifiers'"),
        ("metadata.k", "eq", "x", "ignore_case needs a path below the metadata key 'k'"),
    ],
)
def test_ignore_case_is_refused_where_it_has_no_meaning(field: str, op: str, value, message: str) -> None:
    with pytest.raises(QueryTranslationError, match=message):
        _build_filter_predicate(FilterNode(field=field, op=op, value=value, ignore_case=True), None)


@pytest.mark.parametrize("op", ["contains", "not_contains", "starts_with", "ends_with", "matches"])
def test_ignore_case_lowers_both_sides_of_the_same_pattern(op: str) -> None:
    node = FilterNode(field="metadata.k.name", op=op, value="A_b*", ignore_case=True)
    sql, params = _compiled(_build_filter_predicate(node, None))
    pattern = {"contains": "%A/_b*%", "not_contains": "%A/_b*%", "starts_with": "A/_b*%", "ends_with": "%A/_b*"}
    assert pattern.get(op, "A/_b%") in params
    assert "lower((metadata_entries_1.data ->> %(data_1)s))" in sql
    assert f"{'NOT LIKE' if op == 'not_contains' else 'LIKE'} lower(%(param_" in sql
