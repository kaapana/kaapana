"""Input the database cannot store answers 4xx through the whole stack, against a LIVE API.

Skipped unless ``DATA_API_LIVE_URL`` points at a running API backed by real
Postgres, e.g.::

    DATA_API_LIVE_URL=http://localhost:8093/v1 python -m pytest tests/test_request_errors_live.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

LIVE_URL = os.environ.get("DATA_API_LIVE_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="set DATA_API_LIVE_URL to run the live request error tests")

NUL = "\x00"
_NUL_DETAIL = "Text must not contain NUL (\\u0000) characters"


def _where(field: str, op: str, value) -> dict:
    return {"type": "filter", "field": field, "op": op, "value": value}


@pytest_asyncio.fixture
async def ctx():
    """Client, a registered permissive key and two entities.

    Entities the client creates and keys it registers are deleted afterwards, which also deletes
    their metadata, links and artifacts.
    """
    created: list[str] = []
    registered: list[str] = []

    async def track(response: httpx.Response) -> None:
        if response.request.method != "POST" or response.status_code != 200:
            return
        await response.aread()
        path = response.request.url.path
        if path.endswith("/entities"):
            created.append(response.json()["id"])
        elif path.endswith("/entities/ensure") and response.json()["created"]:
            created.append(response.json()["entity"]["id"])
        elif "/metadata/keys/" in path:
            registered.append(response.json()["key"])

    async with httpx.AsyncClient(base_url=LIVE_URL, timeout=60.0, event_hooks={"response": [track]}) as client:
        key = f"t-{uuid4().hex[:8]}"
        (await client.post(f"/metadata/keys/{key}", json={"type": "object"})).raise_for_status()
        entity, peer = str(uuid4()), str(uuid4())
        for entity_id in (entity, peer):
            (await client.post("/entities", json={"id": entity_id})).raise_for_status()
        yield client, key, entity, peer
    # A connection of its own: the server closes the test's after a 500.
    async with httpx.AsyncClient(base_url=LIVE_URL, timeout=60.0) as cleaner:
        for entity_id in created:
            await cleaner.delete(f"/entities/{entity_id}")
        for registered_key in registered:
            await cleaner.delete(f"/metadata/keys/{quote(registered_key, safe='')}")


def nested(levels: int, leaf=1):
    """A JSON value of exactly ``levels`` nested objects and arrays, alternating."""
    value = leaf
    for level in range(levels):
        value = {"d": value} if level % 2 else [value]
    return value


def _entry(entity: dict, key: str) -> dict:
    return next(entry for entry in entity["metadata"] if entry["key"] == key)


def _data(entity: dict, key: str):
    return _entry(entity, key)["data"]


def _nul_requests(key: str, entity: str, peer: str) -> dict[str, tuple[str, str, dict | None]]:
    by_nul = _where(f"metadata.{key}.a", "eq", NUL)
    nothing = _where("id", "eq", str(uuid4()))
    return {
        "attach-data": ("POST", f"/entities/{entity}/metadata", {"key": key, "data": {"a": NUL}}),
        "attach-key": ("POST", f"/entities/{entity}/metadata", {"key": "k" + NUL, "data": {}}),
        "create-data-key": ("POST", "/entities", {"metadata": [{"key": key, "data": {"a" + NUL: 1}}]}),
        "ensure-entity": (
            "POST",
            "/entities/ensure",
            {"where": nothing, "entity": {"metadata": [{"key": key, "data": {"a": NUL}}]}},
        ),
        "ensure-where": ("POST", "/entities/ensure", {"where": by_nul, "entity": {}}),
        "storage": (
            "POST",
            f"/entities/{entity}/storage-coordinates",
            {"type": "filesystem", "volume": NUL, "path": "p"},
        ),
        "register-key": ("POST", "/metadata/keys/k%00", {"type": "object"}),
        "register-schema": ("POST", f"/metadata/keys/{key}", {"description": NUL}),
        "get-key": ("GET", "/metadata/keys/k%00", None),
        "query-eq": ("POST", "/entities/query", {"where": by_nul}),
        "query-gt": ("POST", "/entities/query", {"where": _where(f"metadata.{key}.a", "gt", NUL)}),
        "query-field": ("POST", "/entities/query", {"where": _where(f"metadata.k{NUL}.a", "eq", 1)}),
        "index-link-type": ("POST", "/entities/query/index", {"where": _where("links", "no_incoming_link", NUL)}),
        "list-links": ("GET", f"/entities/{entity}/links?direction=outgoing&link_type=a%00", None),
        "create-link-type": ("POST", f"/entities/{entity}/links", {"target_id": peer, "link_type": "a" + NUL}),
        "create-link-properties": (
            "POST",
            f"/entities/{entity}/links",
            {"target_id": peer, "link_type": "t", "properties": {"a": NUL}},
        ),
    }


@pytest.mark.asyncio
async def test_nul_anywhere_is_400(ctx) -> None:
    client, key, entity, peer = ctx
    answers = {}
    for name, (method, path, body) in _nul_requests(key, entity, peer).items():
        resp = await client.request(method, path, json=body)
        json_answer = resp.headers["content-type"] == "application/json"
        answers[name] = (resp.status_code, resp.json()["detail"] if json_answer else resp.text)
    assert answers == {name: (400, _NUL_DETAIL) for name in answers}


@pytest.mark.asyncio
async def test_metadata_key_longer_than_its_column_is_422(ctx) -> None:
    client, _, entity, _ = ctx
    long_key = "k" * 256
    nothing = _where("id", "eq", str(uuid4()))
    requests = {
        ("path", "key"): (f"/metadata/keys/{long_key}", {"type": "object"}),
        ("body", "key"): (f"/entities/{entity}/metadata", {"key": long_key, "data": {}}),
        ("body", "metadata", 0, "key"): ("/entities", {"metadata": [{"key": long_key, "data": {}}]}),
        ("body", "entity", "metadata", 0, "key"): (
            "/entities/ensure",
            {"where": nothing, "entity": {"metadata": [{"key": long_key, "data": {}}]}},
        ),
    }
    for loc, (path, body) in requests.items():
        resp = await client.post(path, json=body)
        assert resp.status_code == 422, path
        [error] = resp.json()["detail"]
        assert (tuple(error["loc"]), error["ctx"]) == (loc, {"max_length": 255})


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["NaN", "1e400"])
@pytest.mark.parametrize("target", ["ensure-where", "ensure-entity", "attach"])
async def test_non_finite_numbers_are_400(ctx, target: str, number: str) -> None:
    client, key, entity, _ = ctx
    data = {"key": key, "data": {"a": "NUMBER"}}
    path, body = {
        "ensure-where": ("/entities/ensure", {"where": _where(f"metadata.{key}.a", "gt", "NUMBER"), "entity": {}}),
        "ensure-entity": (
            "/entities/ensure",
            {"where": _where("id", "eq", str(uuid4())), "entity": {"metadata": [data]}},
        ),
        "attach": (f"/entities/{entity}/metadata", data),
    }[target]
    raw = json.dumps(body).replace('"NUMBER"', number)
    resp = await client.post(path, content=raw, headers={"content-type": "application/json"})
    detail = "Numbers must be finite; NaN, Infinity and values beyond ±1.8e308 are refused"
    assert (resp.status_code, resp.json()) == (400, {"detail": detail})


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["metadata.{key}.a", "storage.any"])
@pytest.mark.parametrize("path", ["/entities/query", "/entities/query/index", "/entities/ensure"])
async def test_comparison_with_a_huge_integer_runs(ctx, path: str, field: str) -> None:
    client, key, _, _ = ctx
    where = _where(field.format(key=key), "gt", 10**400)
    body = {"where": where, "entity": {}} if path == "/entities/ensure" else {"where": where}
    resp = await client.post(path, json=body)
    assert resp.status_code == 200
    if path == "/entities/ensure":
        assert resp.json()["created"] is True
    else:
        assert resp.json()["total_count"] == 0


@pytest.mark.asyncio
async def test_concurrent_first_registrations_of_a_key_all_succeed() -> None:
    key = f"t-{uuid4().hex[:8]}"
    schemas = [{"type": "object", "title": f"v{i}"} for i in range(12)]
    async with httpx.AsyncClient(base_url=LIVE_URL, timeout=60.0) as client:
        responses = await asyncio.gather(*(client.post(f"/metadata/keys/{key}", json=schema) for schema in schemas))
        stored = (await client.get(f"/metadata/keys/{key}")).json()["schema"]
        (await client.delete(f"/metadata/keys/{key}")).raise_for_status()
    assert [r.status_code for r in responses] == [200] * len(schemas)
    assert stored in schemas


@pytest.mark.asyncio
async def test_index_refuses_a_sort_it_would_ignore(ctx) -> None:
    client, key, _, _ = ctx
    where = _where(f"metadata.{key}", "has_key", None)
    sorted_index = await client.post("/entities/query/index", json={"where": where, "sort": {"field": "id"}})
    unsorted_index = await client.post("/entities/query/index", json={"where": where, "sort": None})
    assert sorted_index.status_code == 400
    assert "sort" in sorted_index.json()["detail"]
    assert unsorted_index.status_code == 200


@pytest.mark.asyncio
async def test_upload_with_a_filename_beyond_its_column_is_422_and_keeps_the_artifact(ctx) -> None:
    client, key, entity, _ = ctx
    url = f"/entities/{entity}/metadata/{key}/artifacts/a1"
    (await client.post(url, files={"file": ("first.txt", b"first")})).raise_for_status()

    resp = await client.post(url, files={"file": ("f" * 513, b"second")})

    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert (error["loc"], error["ctx"]) == (["filename"], {"max_length": 512})
    assert (await client.get(url)).content == b"first"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header", ['filename="a\x00b"\r\nContent-Type: text/plain', 'filename="f"\r\nContent-Type: a\x00b']
)
async def test_upload_with_nul_in_filename_or_type_is_422_and_keeps_the_artifact(ctx, header: str) -> None:
    client, key, entity, _ = ctx
    url = f"/entities/{entity}/metadata/{key}/artifacts/a1"
    (await client.post(url, files={"file": ("first.txt", b"first")})).raise_for_status()
    body = f'--b\r\nContent-Disposition: form-data; name="file"; {header}\r\n\r\nsecond\r\n--b--\r\n'.encode()

    resp = await client.post(url, content=body, headers={"content-type": "multipart/form-data; boundary=b"})

    assert resp.status_code == 422
    assert (await client.get(url)).content == b"first"


@pytest.mark.asyncio
async def test_a_body_100_levels_deep_round_trips_through_every_answer(ctx) -> None:
    client, key, entity, _ = ctx
    # Each body is exactly 100 levels deep: the wrappers around the data count too.
    attach_data, create_data, ensure_data = {"d": nested(98)}, {"d": nested(96)}, {"d": nested(95)}
    schema = {"type": "object", "x": nested(99)}

    attached = await client.post(f"/entities/{entity}/metadata", json={"key": key, "data": attach_data})
    anchor = (await client.post("/entities", json={})).json()["id"]
    created = await client.post("/entities", json={"metadata": [{"key": key, "data": create_data}]})
    by_id = _where("id", "eq", str(uuid4()))
    ensure_body = {"where": by_id, "entity": {"id": by_id["value"], "metadata": [{"key": key, "data": ensure_data}]}}
    ensured = [await client.post("/entities/ensure", json=ensure_body) for _ in range(2)]
    schema_key = f"t-{uuid4().hex[:8]}"
    registered = await client.post(f"/metadata/keys/{schema_key}", json=schema)

    assert _data(attached.json(), key) == attach_data
    assert _data((await client.get(f"/entities/{entity}")).json(), key) == attach_data
    query = await client.post("/entities/query", json={"where": _where("id", "eq", entity)})
    assert _data(query.json()["results"][0], key) == attach_data
    assert _data(created.json(), key) == create_data
    records = await client.get("/entities/records", params={"cursor": anchor, "limit": 1})
    assert [_data(e, key) for e in records.json()["items"]] == [create_data]
    assert [(r.json()["created"], _data(r.json()["entity"], key)) for r in ensured] == [
        (True, ensure_data),
        (False, ensure_data),
    ]
    assert registered.json()["schema"] == schema
    assert (await client.get(f"/metadata/keys/{schema_key}")).json()["schema"] == schema


@pytest.mark.asyncio
async def test_a_body_101_levels_deep_is_refused_before_anything_is_written(ctx) -> None:
    client, key, entity, _ = ctx
    before = (await client.get(f"/entities/{entity}")).json()
    new_id, schema_key = str(uuid4()), f"t-{uuid4().hex[:8]}"
    by_id = _where("id", "eq", new_id)
    deep_entry = {"key": key, "data": {"d": nested(96)}}
    requests = [
        (f"/entities/{entity}/metadata", {"key": key, "data": {"d": nested(99)}}),
        ("/entities", {"id": new_id, "metadata": [{"key": key, "data": {"d": nested(97)}}]}),
        ("/entities/ensure", {"where": by_id, "entity": {"id": new_id, "metadata": [deep_entry]}}),
        (f"/metadata/keys/{schema_key}", {"type": "object", "x": nested(100)}),
    ]
    for path, body in requests:
        resp = await client.post(path, json=body)
        assert (resp.status_code, resp.json()) == (400, {"detail": "JSON nested deeper than 100 levels is refused"})
    assert (await client.get(f"/entities/{entity}")).json() == before
    assert (await client.get(f"/entities/{new_id}")).status_code == 404
    assert (await client.get(f"/metadata/keys/{schema_key}")).status_code == 400


@pytest.mark.asyncio
async def test_a_storage_index_beyond_any_list_is_400(ctx) -> None:
    client, _, entity, _ = ctx
    resp = await client.delete(f"/entities/{entity}/storage-coordinates", params={"index": "9" * 23})
    assert (resp.status_code, resp.json()) == (400, {"detail": "Invalid storage coordinate index"})


@pytest.mark.asyncio
async def test_download_of_a_listed_artifact_without_a_file_is_404(ctx) -> None:
    client, key, entity, _ = ctx
    entry = {"key": key, "data": {}, "artifacts": [{"id": "listed-only"}]}
    (await client.post(f"/entities/{entity}/metadata", json=entry)).raise_for_status()
    resp = await client.get(f"/entities/{entity}/metadata/{key}/artifacts/listed-only")
    assert (resp.status_code, resp.json()) == (404, {"detail": "Artifact file is missing"})


@pytest.mark.asyncio
async def test_download_names_a_file_outside_latin_1(ctx) -> None:
    client, key, entity, _ = ctx
    url = f"/entities/{entity}/metadata/{key}/artifacts/a1"
    (await client.post(url, files={"file": ("漢字😀.txt", b"payload", "text/plain")})).raise_for_status()
    resp = await client.get(url)
    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == "attachment; filename*=utf-8''%E6%BC%A2%E5%AD%97%F0%9F%98%80.txt"
    assert resp.content == b"payload"


SIZE_LIMIT = 2**63 - 1  # the size_bytes column


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [SIZE_LIMIT + 1])
async def test_an_artifact_size_beyond_its_column_is_422(ctx, size: int) -> None:
    client, key, entity, _ = ctx
    entry = {"key": key, "data": {}, "artifacts": [{"id": "big", "size_bytes": size}]}
    resp = await client.post(f"/entities/{entity}/metadata", json=entry)
    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert (error["loc"][-1], error["ctx"]) == ("size_bytes", {"le": SIZE_LIMIT})


@pytest.mark.asyncio
async def test_an_artifact_size_beyond_32_bits_is_recorded(ctx) -> None:
    client, key, entity, _ = ctx
    entry = {"key": key, "data": {}, "artifacts": [{"id": "big", "size_bytes": 5 * 2**30}]}
    resp = await client.post(f"/entities/{entity}/metadata", json=entry)
    assert resp.status_code == 200
    stored = _entry(resp.json(), key)["artifacts"]
    assert [(a["id"], a["size_bytes"]) for a in stored] == [("big", 5 * 2**30)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "artifact_id, reason",
    [("%2E%2E", "name other folders"), ("%2E", "name other folders"), ("a%00b", "NUL"), ("%C3%A9" * 128, "255 bytes")],
    ids=["dotdot", "dot", "nul", "256-bytes"],
)
async def test_upload_refuses_an_artifact_id_that_names_no_file_of_its_own(ctx, artifact_id: str, reason: str) -> None:
    client, key, entity, _ = ctx
    resp = await client.post(f"/entities/{entity}/metadata/{key}/artifacts/{artifact_id}", files={"file": ("f", b"x")})
    assert resp.status_code == 400
    assert reason in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["%2E%2E", "%2E"], ids=["dotdot", "dot"])
async def test_dot_keys_cannot_be_registered(key: str) -> None:
    async with httpx.AsyncClient(base_url=LIVE_URL, timeout=60.0) as client:
        resp = await client.post(f"/metadata/keys/{key}", json={"type": "object"})
    assert resp.status_code == 400
    assert "is not allowed" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_id", ["report-validation", "a.b", "...", "with space", "ünïcødé", "é" * 127])
async def test_usable_artifact_ids_upload_and_download(ctx, artifact_id: str) -> None:
    client, key, entity, _ = ctx
    url = f"/entities/{entity}/metadata/{key}/artifacts/{quote(artifact_id, safe='')}"
    uploaded = await client.post(url, files={"file": ("report.html", b"<p>ok</p>", "text/html")})
    assert uploaded.status_code == 200
    [entry] = [m for m in uploaded.json()["metadata"] if m["key"] == key]
    assert [a["id"] for a in entry["artifacts"]] == [artifact_id]
    assert (await client.get(url)).content == b"<p>ok</p>"
