from uuid import UUID

import pytest
from app.models.domain import DataEntity
from app.models.query import FilterNode, QueryOp
from app.services.entity_query import QueryTranslationError, _build_filter_predicate
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql


def _sql(clause) -> str:
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})).lower()


def test_identifier_contains_runs_the_indexable_overlap_as_an_initplan() -> None:
    node = FilterNode(field="alternative_identifiers", op=QueryOp.CONTAINS, value=["a:1", "b:2"])
    sql = " ".join(str(_build_filter_predicate(node, None).compile(dialect=postgresql.dialect())).lower().split())
    assert sql.startswith("data_entities.id = any (array((select data_entities_1.id from data_entities as")
    assert "where data_entities_1.alternative_identifiers && " in sql


def test_identifier_contains_empty_list_matches_nothing() -> None:
    node = FilterNode(field="alternative_identifiers", op=QueryOp.CONTAINS, value=[])
    assert _sql(_build_filter_predicate(node, None)) == "false"


@pytest.mark.parametrize("op", [QueryOp.EQ, QueryOp.IN, QueryOp.STARTS_WITH, QueryOp.HAS_KEY])
def test_identifier_rejects_other_operators(op: QueryOp) -> None:
    with pytest.raises(QueryTranslationError, match=f"Operator '{op.value}' is not supported"):
        _build_filter_predicate(FilterNode(field="alternative_identifiers", op=op, value="x"), None)


@pytest.mark.parametrize(
    "value",
    [None, 5, True, {"a": 1}, [["x"]], ["x", None], "nul\x00", ["ok", "nul\x00"]],
    ids=["null", "int", "bool", "dict", "nested-list", "list-with-null", "nul", "list-with-nul"],
)
def test_identifier_value_must_be_strings_without_nul(value: object) -> None:
    node = FilterNode(field="alternative_identifiers", op=QueryOp.CONTAINS, value=value)
    with pytest.raises(QueryTranslationError, match="'alternative_identifiers'"):
        _build_filter_predicate(node, None)


def test_entity_without_id_gets_a_fresh_uuid() -> None:
    first, second = DataEntity.model_validate({}), DataEntity.model_validate({})
    assert isinstance(first.id, UUID) and first.id != second.id
    assert first.alternative_identifiers == []


@pytest.mark.parametrize("bad", ["", "x" * 513, "nul\x00byte"], ids=["empty", "too-long", "nul"])
def test_identifier_is_bounded_and_without_nul(bad: str) -> None:
    with pytest.raises(ValidationError) as exc:
        DataEntity.model_validate({"alternative_identifiers": ["ok", bad]})
    assert [error["loc"] for error in exc.value.errors()] == [("alternative_identifiers", 1)]
