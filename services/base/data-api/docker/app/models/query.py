from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from uuid import UUID

from app.models.domain import METADATA_KEY_MAX_LENGTH
from pydantic import BaseModel, Field


class QueryOp(str, Enum):
    EQ = "eq"
    LT = "lt"
    LTE = "lte"
    GT = "gt"
    GTE = "gte"
    IN = "in"
    NOT_IN = "not_in"
    CONTAINS = "contains"
    NOT_CONTAINS = "not_contains"
    STARTS_WITH = "starts_with"
    ENDS_WITH = "ends_with"
    MATCHES = "matches"
    HAS_KEY = "has_key"
    HAS_OUTGOING_LINK = "has_outgoing_link"
    HAS_INCOMING_LINK = "has_incoming_link"
    DESCENDANT_OF = "descendant_of"
    ANCESTOR_OF = "ancestor_of"
    NO_INCOMING_LINK = "no_incoming_link"


class FilterNode(BaseModel):
    type: Literal["filter"] = "filter"
    field: str = Field(
        ...,
        description="Dotted path like 'id' or 'metadata.acquisition.value'",
    )
    op: QueryOp
    value: Any = Field(
        None,
        description=(
            "Operand for the operator. Omitted for presence ops like 'has_key'. contains, not_contains, "
            "starts_with and ends_with match text literally ('%', '_', '*' and '\\' included); matches compares "
            "the whole text with a pattern where '*' is any run of characters and '\\*' / '\\\\' a literal star / "
            "backslash, and takes only a string (anything else is a 400). Text matching is case-sensitive unless "
            "ignore_case is set. contains / not_contains compare whole elements of a metadata list; starts_with / "
            "ends_with / matches never match a metadata list."
        ),
    )
    ignore_case: bool = Field(
        False,
        description=(
            "Compare text regardless of case: for eq, in, not_in, contains, not_contains, starts_with, ends_with "
            "and matches on a path below a metadata key; with any other operator or field it is a 400. Only a "
            "string operand (for in / not_in, each string member) against a stored string, or for contains / "
            "not_contains against each string element of a stored list, ignores case; numbers, booleans, null and "
            "other values compare exactly as without it. The wildcard and literal rules are unchanged. Case is "
            "mapped with the database's lower() under its collation: locale-dependent and not a full Unicode case "
            "fold ('Ü' matches 'ü' under en_US.utf8, 'ß' never matches 'SS'). Such a filter uses no index."
        ),
    )


class GroupNode(BaseModel):
    type: Literal["group"] = "group"
    op: Literal["and", "or"] = "and"
    children: List["QueryNode"]


QueryNode = Union[FilterNode, GroupNode]


class SortSpec(BaseModel):
    """Single-key sort for a paged entity query.

    ``field`` reuses the filter dotted-path convention: ``created_at``, ``id``,
    or ``metadata.<key>.<dot.path>``. ``created_at``/``id`` use the existing
    index (cheap, any table size). A ``metadata.*`` path sorts the
    constraint-narrowed set with a type cast inferred from the registered schema
    (text fallback); it is capped by ``MAX_SORT_RESULT_SIZE`` to bound its cost.
    """

    field: str = Field(
        ...,
        description="Dotted path to sort by: 'created_at', 'id', or 'metadata.<key>.<dot.path>'.",
    )
    direction: Literal["asc", "desc"] = Field("asc", description="Sort direction. NULLs always sort last.")


class QueryRequest(BaseModel):
    where: Optional[QueryNode] = Field(
        None,
        description="Root of the query tree. If omitted, all entities match.",
    )
    cursor: Optional[UUID] = Field(
        None,
        description="Return entities whose ID is greater than this cursor (exclusive).",
    )
    sort: Optional[SortSpec] = Field(
        None,
        description="Sort key. Omitted ⇒ ascending creation order (created_at, id) — the default.",
    )
    limit: int = Field(
        100,
        ge=1,
        le=10000,
        description="Maximum number of entities to return.",
    )
    metadata_keys: Optional[List[Annotated[str, Field(max_length=METADATA_KEY_MAX_LENGTH)]]] = Field(
        None,
        description="Return only the metadata entries with these keys; [] returns none. Omitted ⇒ all of them.",
    )


class QueryResponse(BaseModel):
    results: List["DataEntity"]
    next_cursor: Optional[UUID] = Field(
        None,
        description="Cursor to request the next page, or null if there are no more results.",
    )
    total_count: int = Field(
        ...,
        description="Total number of entities that match the query before pagination.",
    )


class QueryIndexRequest(BaseModel):
    where: Optional[QueryNode] = Field(
        None,
        description="Root of the query tree. If omitted, all entities match.",
    )
    cursor: Optional[UUID] = Field(
        None,
        description="Skip all entities up to and including this ID when streaming the ordered index.",
    )
    sort: Optional[SortSpec] = Field(
        None,
        description="Refused with 400: the index streams in creation order; sort a paged /entities/query instead.",
    )


MAX_DISTINCT_VALUES = 1000
# The most distinct values one answer may hold: a page of 1000 groups with one full distinct list each.
MAX_DISTINCT_RESPONSE = 1_000_000


class AggregateSpec(BaseModel):
    op: Literal["count", "count_distinct", "sum", "min", "max", "distinct"] = Field(
        ...,
        description=(
            "count: entities in the group (no field). count_distinct and distinct (the distinct values, ascending: "
            "strings by code point, then numbers, then booleans) consider string, number and boolean values. sum "
            "adds the numbers and ignores everything else. min and max compare numbers when the registered schema "
            "declares the path number or integer, otherwise strings by code point; other values are ignored. sum, "
            "min and max are null for a group without such a value. An integer result is exact; one with a "
            "fraction is the nearest double, as every stored fraction is; a result of more than 4300 digits is a "
            f"422. A returned group with more than {MAX_DISTINCT_VALUES} distinct values fails the request with 422 "
            "instead of being cut short."
        ),
    )
    field: Optional[str] = Field(
        None,
        description="'metadata.<key>.<dot.path>'; may name another metadata key than group_by. Omitted for count.",
    )


class AggregateSort(BaseModel):
    by: str = Field(
        "key",
        description="'key' (the group value) or the name of an aggregate other than a distinct one (that is a 400).",
    )
    direction: Literal["asc", "desc"] = Field(
        "asc", description="Sort direction. NULLs sort last; ties are broken by ascending key."
    )


class AggregateRequest(BaseModel):
    where: Optional[QueryNode] = Field(
        None,
        description="Root of the query tree, as for /entities/query. If omitted, all entities match.",
    )
    group_by: str = Field(
        ...,
        description=(
            "'metadata.<key>.<dot.path>'. Entities with the same string, number or boolean value there form a "
            "group; an entity without a value there, or with null, an object or an array, belongs to no group. "
            "Equal numbers are one group (1 and 1.0), keyed without trailing zeros (1)."
        ),
    )
    aggregates: Dict[str, AggregateSpec] = Field(
        default_factory=dict,
        max_length=32,
        description=(
            "Values to compute per group, by a name of the caller's choice ('key' is reserved). limit × the number "
            f"of distinct aggregates × {MAX_DISTINCT_VALUES} must not exceed {MAX_DISTINCT_RESPONSE} (else 422), "
            f"so an answer holds at most {MAX_DISTINCT_RESPONSE} distinct values."
        ),
    )
    sort: Optional[AggregateSort] = Field(
        None,
        description=(
            "Group order. Omitted ⇒ ascending key. Keys order strings first, by code point, then numbers, then "
            "booleans."
        ),
    )
    # The statement binds it as a 4-byte integer.
    offset: int = Field(0, ge=0, le=2**31 - 1, description="Number of groups to skip.")
    limit: int = Field(
        100,
        ge=1,
        le=1000,
        description="Maximum number of groups to return. There is no total; ask for one more to learn if more exist.",
    )


class AggregateGroup(BaseModel):
    key: Any = Field(..., description="The group's value at group_by.")
    aggregates: Dict[str, Any] = Field(..., description="Each requested aggregate by its name.")


class AggregateResponse(BaseModel):
    groups: List[AggregateGroup]


class EnsureEntityRequest(BaseModel):
    """Atomic get-or-create: create ``entity`` only if nothing matches ``where``.

    Generic over entity type — the ``where`` query expresses the identifying
    "these properties" (no dedicated identity column lives on the row). The first
    caller is dataset creation in the incoming-DICOM DAG; any per-identity object
    (a model, a cohort, a per-project singleton) dedups the same way.
    """

    where: "QueryNode" = Field(
        ...,
        description="Match query (same DSL as /entities/query). If any entity matches, it is returned instead of creating.",
    )
    entity: "DataEntity" = Field(
        ...,
        description="Entity to create verbatim if nothing matches. Omit `id` to have one minted.",
    )


class EnsureEntityResponse(BaseModel):
    created: bool = Field(
        ...,
        description="True if ``entity`` was inserted; False if an existing match was returned.",
    )
    entity: "DataEntity" = Field(..., description="The created entity, or the pre-existing match.")


from app.models.domain import DataEntity  # noqa: E402

QueryResponse.model_rebuild()
GroupNode.model_rebuild()
EnsureEntityRequest.model_rebuild()
EnsureEntityResponse.model_rebuild()
