import json
from uuid import UUID

import pytest
from data_api_auth import (
    Caller,
    Forbidden,
    Right,
    caller_from_claims,
    extract_token,
    parse_project_header,
    require,
    resolve_scope,
)

P1 = UUID("11111111-1111-1111-1111-111111111111")
P2 = UUID("22222222-2222-2222-2222-222222222222")
P3 = UUID("33333333-3333-3333-3333-333333333333")


def caller(*, admin=False, **held):
    return Caller(sub="u1", is_admin=admin, projects={r: frozenset(held.get(r.name, ())) for r in Right})


ADMIN = caller(admin=True)
READER = caller(METADATA_READ={P1, P2}, DATA_READ={P1})
WRITER = caller(METADATA_WRITE={P1})
NOBODY = caller()


def check(fn, args, expected):
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fn(*args)
    else:
        assert fn(*args) == expected


@pytest.mark.parametrize(
    ("authorization", "forwarded", "expected"),
    [
        pytest.param("Bearer abc", "fwd", "abc", id="bearer_wins_over_forwarded"),
        pytest.param("bearer abc", None, "abc", id="scheme_lowercase"),
        pytest.param("BEARER abc", None, "abc", id="scheme_uppercase"),
        pytest.param("Basic abc", "fwd", "fwd", id="other_scheme_falls_back"),
        pytest.param("Bearer ", "fwd", "fwd", id="empty_bearer_falls_back"),
        pytest.param("Bearer", None, None, id="bare_scheme"),
        pytest.param(None, "fwd", "fwd", id="forwarded_only"),
        pytest.param("", "", None, id="both_empty"),
        pytest.param(None, None, None, id="both_missing"),
    ],
)
def test_extract_token(authorization, forwarded, expected):
    assert extract_token(authorization, forwarded) == expected


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        pytest.param(
            {
                "sub": "u1",
                "kaapana.ai/metadata": [f"read_{P1}", f"write_{P2}"],
                "kaapana.ai/data": [f"read_{P1}"],
            },
            caller(METADATA_READ={P1}, METADATA_WRITE={P2}, DATA_READ={P1}),
            id="rights_per_project",
        ),
        pytest.param({"sub": "u1", "realm_access": {"roles": ["user", "admin"]}}, ADMIN, id="admin_role"),
        pytest.param({"sub": "u1", "realm_access": {"roles": "xadminx"}}, NOBODY, id="roles_as_str_not_admin"),
        pytest.param({"sub": "u1", "realm_access": {"roles": {"admin": 1}}}, NOBODY, id="roles_as_dict_not_admin"),
        pytest.param({"sub": "u1", "realm_access": "admin"}, NOBODY, id="realm_access_not_dict"),
        pytest.param({"sub": "u1", "realm_access": {}}, NOBODY, id="roles_missing"),
        pytest.param({"sub": "u1", "kaapana.ai/metadata": ["read"]}, NOBODY, id="item_without_underscore"),
        pytest.param({"sub": "u1", "kaapana.ai/metadata": ["read_nope"]}, NOBODY, id="item_bad_uuid"),
        pytest.param(
            {"sub": "u1", "kaapana.ai/metadata": [42, None, {"read": str(P2)}, f"read_{P1}"]},
            caller(METADATA_READ={P1}),
            id="non_str_items_skipped",
        ),
        pytest.param({"sub": "u1", "kaapana.ai/metadata": f"read_{P1}"}, NOBODY, id="claim_not_list"),
        pytest.param({"sub": "u1", "kaapana.ai/metadata": [f"manage_{P1}"]}, NOBODY, id="wrong_claim_value"),
        pytest.param({"sub": "u1", "kaapana.ai/metadata": [f"read_write_{P1}"]}, NOBODY, id="underscored_value"),
        pytest.param({"sub": "u1", "kaapana.ai/aii": [f"manage_users_{P1}"]}, NOBODY, id="other_claim_key"),
        pytest.param({}, ValueError, id="sub_missing"),
        pytest.param({"sub": ""}, ValueError, id="sub_empty"),
        pytest.param({"sub": 7}, ValueError, id="sub_not_str"),
    ],
)
def test_caller_from_claims(claims, expected):
    check(caller_from_claims, (claims,), expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, None, id="missing"),
        pytest.param("", None, id="empty"),
        pytest.param(json.dumps({"id": str(P1), "name": "p", "short_id": "abc"}), P1, id="enriched_project"),
        pytest.param("garbage", ValueError, id="not_json"),
        pytest.param(json.dumps([str(P1)]), ValueError, id="not_object"),
        pytest.param(json.dumps(str(P1)), ValueError, id="bare_string"),
        pytest.param(json.dumps({"name": "p"}), ValueError, id="id_missing"),
        pytest.param(json.dumps({"id": 5}), ValueError, id="id_not_str"),
        pytest.param(json.dumps({"id": "nope"}), ValueError, id="id_bad_uuid"),
    ],
)
def test_parse_project_header(raw, expected):
    check(parse_project_header, (raw,), expected)


@pytest.mark.parametrize(
    ("who", "right", "header", "expected"),
    [
        pytest.param(ADMIN, Right.METADATA_WRITE, None, None, id="admin_unrestricted"),
        pytest.param(ADMIN, Right.METADATA_WRITE, P3, frozenset({P3}), id="admin_narrowed_by_header"),
        pytest.param(READER, Right.METADATA_READ, None, frozenset({P1, P2}), id="member_all_granting_projects"),
        pytest.param(READER, Right.METADATA_READ, P2, frozenset({P2}), id="member_header_granted"),
        pytest.param(READER, Right.METADATA_WRITE, P1, Forbidden, id="read_only_member_asks_write"),
        pytest.param(WRITER, Right.METADATA_READ, P1, Forbidden, id="write_only_member_asks_read"),
        pytest.param(READER, Right.METADATA_READ, P3, Forbidden, id="non_member_header"),
        pytest.param(READER, Right.DATA_READ, None, frozenset({P1}), id="data_independent_of_metadata"),
        pytest.param(NOBODY, Right.METADATA_READ, None, frozenset(), id="no_rights_empty_scope"),
    ],
)
def test_resolve_scope(who, right, header, expected):
    check(resolve_scope, (who, right, header), expected)


@pytest.mark.parametrize(
    ("who", "right", "project", "header", "expected"),
    [
        pytest.param(ADMIN, Right.METADATA_WRITE, P3, None, None, id="admin_anywhere"),
        pytest.param(ADMIN, Right.METADATA_WRITE, P1, P1, None, id="admin_inside_header"),
        pytest.param(ADMIN, Right.METADATA_WRITE, P2, P1, Forbidden, id="admin_outside_header"),
        pytest.param(READER, Right.METADATA_READ, P2, None, None, id="member_granted"),
        pytest.param(READER, Right.METADATA_READ, P1, P1, None, id="member_inside_header"),
        pytest.param(READER, Right.METADATA_READ, P2, P1, Forbidden, id="member_outside_header"),
        pytest.param(READER, Right.METADATA_READ, P3, None, Forbidden, id="non_member"),
        pytest.param(WRITER, Right.METADATA_READ, P1, None, Forbidden, id="write_does_not_imply_read"),
        pytest.param(READER, Right.METADATA_WRITE, P1, None, Forbidden, id="read_does_not_imply_write"),
    ],
)
def test_require(who, right, project, header, expected):
    check(require, (who, right, project, header), expected)
