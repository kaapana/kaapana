"""Unit tests for DataClient — async, no network (httpx.MockTransport)."""

import asyncio
import json
import random
from uuid import UUID

import httpx
import pytest
from data_api import DataClient, shared_http_client
from data_api_auth import parse_project_header


def _client(handler):
    return DataClient(base_url="http://data-api/v1", transport=httpx.MockTransport(handler))


async def test_query_index_collects_items():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"total_count": 2, "items": ["a", "b"], "next_cursor": None})

    async with _client(handler) as client:
        ids = await client.query_index({"type": "filter", "field": "metadata.model", "op": "has_key"})

    assert ids == ["a", "b"]
    assert calls[0].url.path.endswith("/entities/query/index")
    body = json.loads(calls[0].content)
    assert body["where"]["op"] == "has_key"


async def test_query_index_paginates_on_cursor():
    pages = [
        {"items": ["a"], "next_cursor": "c1"},
        {"items": ["b"], "next_cursor": None},
    ]
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=pages[len(bodies) - 1])

    async with _client(handler) as client:
        assert await client.query_index(None) == ["a", "b"]

    assert len(bodies) == 2
    assert bodies[1]["cursor"] == "c1"


async def test_resolve_dataset_members_builds_descendant_query():
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"items": ["m1"], "next_cursor": None})

    extra = {"type": "filter", "field": "metadata.model", "op": "has_key"}
    async with _client(handler) as client:
        ids = await client.resolve_dataset_members("ds-1", extra_where=extra)

    assert ids == ["m1"]
    where = captured["body"]["where"]
    assert where["op"] == "and"
    by_op = {c["op"]: c for c in where["children"]}
    assert "has_key" in by_op
    # The server refuses a filter without a field.
    assert by_op["descendant_of"] == {
        "type": "filter",
        "field": "links",
        "op": "descendant_of",
        "value": {"entity_id": "ds-1", "link_type": "contains"},
    }


async def test_query_sends_metadata_keys_only_when_given():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [], "next_cursor": None, "total_count": 0})

    async with _client(handler) as client:
        await client.query({"type": "filter", "field": "id", "op": "in", "value": ["e1"]})
        await client.query(None, metadata_keys=["permissions", "dicom-series"])
        await client.query(None, metadata_keys=[])

    assert [body.get("metadata_keys", "absent") for body in bodies] == ["absent", ["permissions", "dicom-series"], []]


async def test_aggregate_posts_the_request_and_sends_sort_only_when_given():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"groups": [{"key": "1.2.3", "aggregates": {"series": 2}}]})

    where = {"type": "filter", "field": "metadata.series.modality", "op": "eq", "value": "CT"}
    count = {"series": {"op": "count"}}
    async with _client(handler) as client:
        out = await client.aggregate("metadata.series.study", count, where=where, offset=100, limit=26)
        await client.aggregate("metadata.series.study", sort={"by": "key", "direction": "desc"})

    assert {(request.method, request.url.path) for request in requests} == {("POST", "/v1/entities/query/aggregate")}
    assert json.loads(requests[0].content) == {
        "where": where,
        "group_by": "metadata.series.study",
        "aggregates": count,
        "offset": 100,
        "limit": 26,
    }
    assert json.loads(requests[1].content) == {
        "where": None,
        "group_by": "metadata.series.study",
        "aggregates": {},
        "offset": 0,
        "limit": 100,
        "sort": {"by": "key", "direction": "desc"},
    }
    assert out == {"groups": [{"key": "1.2.3", "aggregates": {"series": 2}}]}


async def test_get_entity_sends_metadata_keys_only_when_given():
    urls = []

    def handler(request):
        urls.append(request.url)
        return httpx.Response(200, json={"id": "e1", "metadata": []})

    async with _client(handler) as client:
        await client.get_entity("e1")
        await client.get_entity("e1", metadata_keys=["permissions", "dicom-series"])
        await client.get_entity("e1", metadata_keys=[])

    assert {url.path for url in urls} == {"/v1/entities/e1"}
    assert urls[0].query == b""
    assert urls[1].params.get_list("metadata_keys") == ["permissions", "dicom-series"]
    # httpx would drop an empty list; the server matches no metadata entry to "".
    assert urls[2].params.get_list("metadata_keys") == [""]


async def test_register_metadata_schema_posts_to_key():
    captured = {}

    def handler(request):
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"key": "model", "schema": captured["body"]})

    schema = {"type": "object", "additionalProperties": True}
    async with _client(handler) as client:
        out = await client.register_metadata_schema("model", schema)

    assert captured["path"].endswith("/metadata/keys/model")
    assert captured["body"] == schema
    assert out["key"] == "model"


async def test_list_metadata_keys_gets_the_registered_keys():
    captured = {}

    def handler(request):
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(200, json=["dataset", "model"])

    async with _client(handler) as client:
        assert await client.list_metadata_keys() == ["dataset", "model"]

    assert captured == {"method": "GET", "path": "/v1/metadata/keys"}


async def test_get_metadata_schema_answers_the_schema_or_none_for_an_unknown_key():
    paths = []
    schema = {"type": "object"}

    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/model"):
            return httpx.Response(200, json={"key": "model", "schema": schema})
        return httpx.Response(404, json={"detail": "Metadata schema not found"})

    async with _client(handler) as client:
        assert await client.get_metadata_schema("model") == schema
        assert await client.get_metadata_schema("other") is None

    assert paths == ["/v1/metadata/keys/model", "/v1/metadata/keys/other"]


async def test_get_metadata_schema_raises_any_other_refusal():
    async with _client(lambda request: httpx.Response(403, json={"detail": "no"})) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_metadata_schema("model")


async def test_create_entity_and_attach_metadata():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "e1"})

    async with _client(handler) as client:
        await client.create_entity({"id": "e1", "metadata": []})
        await client.attach_metadata("e1", "permissions", {"project": "p", "owner": None})

    assert seen[0][0] == "POST" and seen[0][1].endswith("/entities")
    assert seen[1][1].endswith("/entities/e1/metadata")
    assert seen[1][2] == {
        "key": "permissions",
        "data": {"project": "p", "owner": None},
        "artifacts": [],
    }


async def test_create_link_posts_contains_edge_by_default():
    captured = {}

    def handler(request):
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "l1",
                "source_id": "ds-1",
                "target_id": "series-1",
                "link_type": "contains",
                "properties": {},
            },
        )

    async with _client(handler) as client:
        out = await client.create_link("ds-1", "series-1")

    assert captured["method"] == "POST"
    assert captured["path"].endswith("/entities/ds-1/links")
    assert captured["body"] == {
        "target_id": "series-1",
        "link_type": "contains",
        "properties": {},
    }
    assert out["link_type"] == "contains"


async def test_ensure_entity_posts_where_and_entity():
    captured = {}

    def handler(request):
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"created": True, "entity": {"id": "ds-new"}},
        )

    where = {
        "type": "filter",
        "field": "metadata.dataset.name",
        "op": "eq",
        "value": "Study A",
    }
    entity = {"id": "ds-new", "metadata": []}
    async with _client(handler) as client:
        out = await client.ensure_entity(where=where, entity=entity)

    assert captured["method"] == "POST"
    assert captured["path"].endswith("/entities/ensure")
    assert captured["body"] == {"where": where, "entity": entity}
    assert out["created"] is True
    assert out["entity"]["id"] == "ds-new"


async def test_auth_token_forwarded_as_headers():
    captured = {}

    def handler(request):
        captured["auth"] = request.headers.get("authorization")
        captured["fwd"] = request.headers.get("x-forwarded-access-token")
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    client = DataClient(
        base_url="http://data-api/v1",
        access_token="tok",
        transport=httpx.MockTransport(handler),
    )
    async with client:
        await client.query_index(None)

    assert captured["auth"] == "Bearer tok"
    assert captured["fwd"] == "tok"


async def test_token_callable_is_asked_before_every_request():
    tokens = iter(["tok-1", "tok-2"])
    seen = []

    def handler(request):
        seen.append((request.headers.get("authorization"), request.headers.get("x-forwarded-access-token")))
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    async with DataClient(
        base_url="http://data-api/v1", access_token=lambda: next(tokens), transport=httpx.MockTransport(handler)
    ) as client:
        await client.query_index(None)
        await client.query_index(None)

    assert seen == [("Bearer tok-1", "tok-1"), ("Bearer tok-2", "tok-2")]


async def test_token_callable_is_asked_again_for_a_retry(sleeps):
    tokens = iter(["expired", "fresh"])
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-forwarded-access-token"))
        if len(seen) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    async with DataClient(
        base_url="http://data-api/v1", access_token=lambda: next(tokens), transport=httpx.MockTransport(handler)
    ) as client:
        await client.query_index(None)

    assert seen == ["expired", "fresh"]


async def test_project_is_sent_as_the_header_data_api_auth_parses():
    project = "4f1c2a9e-0000-4000-8000-000000000001"
    headers = []

    def handler(request):
        headers.append(request.headers.get("project"))
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    async with DataClient(
        base_url="http://data-api/v1", project=project, transport=httpx.MockTransport(handler)
    ) as client:
        await client.query_index(None)
    async with _client(handler) as client:
        await client.query_index(None)

    assert parse_project_header(headers[0]) == UUID(project)
    assert headers[1] is None


async def test_clients_on_one_shared_client_send_their_own_token_project_and_timeout_however_interleaved():
    project = "4f1c2a9e-0000-4000-8000-000000000001"
    both_sending = asyncio.Barrier(2)
    seen = []

    async def handler(request):
        await both_sending.wait()
        seen.append((request.headers["authorization"], request.headers.get("project"), request.extensions["timeout"]))
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    async with shared_http_client(httpx.MockTransport(handler)) as shared:
        first = DataClient(base_url="http://data-api/v1", access_token="tok-1", project=project, http_client=shared)
        second = DataClient(base_url="http://data-api/v1", access_token="tok-2", timeout=5, http_client=shared)
        async with first, second:
            await asyncio.gather(first.query_index(None), second.query_index(None))
        assert not shared.is_closed
        assert (shared.auth, "project" in shared.headers) == (None, False)

    assert sorted(seen, key=str) == [
        ("Bearer tok-1", json.dumps({"id": project}), httpx.Timeout(30).as_dict()),
        ("Bearer tok-2", None, httpx.Timeout(5).as_dict()),
    ]


async def test_on_a_shared_client_the_timeout_and_a_missing_token_are_the_clients_own():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "e-1"})

    async with (
        shared_http_client(httpx.MockTransport(handler)) as shared,
        DataClient(base_url="http://data-api/v1", http_client=shared) as client,
    ):
        await client.get_entity("e-1")
        await client.upload_artifact("e-1", "model", "a-1", b"x")

    assert ["authorization" in request.headers for request in seen] == [False, False]
    assert [request.extensions["timeout"] for request in seen] == [httpx.Timeout(30).as_dict()] * 2


async def test_on_the_shared_http_client_no_cookie_an_answer_sets_goes_with_a_later_request():
    seen = []

    def handler(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "sid=first-caller; Path=/"}, json={"id": "e-1"})

    async with shared_http_client(httpx.MockTransport(handler)) as shared:
        for token in ("tok-1", "tok-2"):
            async with DataClient(base_url="http://data-api/v1", access_token=token, http_client=shared) as client:
                await client.get_entity("e-1")

    assert seen == [None, None]


@pytest.mark.parametrize(
    "shared",
    [shared_http_client, lambda transport: httpx.AsyncClient(transport=transport, follow_redirects=True)],
    ids=["shared-http-client", "one-that-follows"],
)
async def test_on_a_shared_client_no_redirect_is_followed(shared):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://elsewhere/steal"})

    async with (
        shared(httpx.MockTransport(handler)) as client,
        DataClient(base_url="http://data-api/v1", access_token="tok", retries=0, http_client=client) as data,
    ):
        with pytest.raises(httpx.HTTPStatusError):
            await data.get_entity("e-1")

    assert seen == ["data-api"]


@pytest.mark.parametrize(
    "carried",
    [{"auth": ("user", "secret")}, {"headers": {"Project": '{"id": "p"}'}}, {"cookies": {"sid": "someone"}}],
    ids=["auth", "header", "cookie"],
)
async def test_a_shared_client_carrying_auth_cookies_or_default_headers_is_refused(carried):
    async with httpx.AsyncClient(**carried) as shared:
        with pytest.raises(ValueError, match="must carry no auth, cookies or default headers"):
            DataClient(base_url="http://data-api/v1", access_token="tok", http_client=shared)


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def _sleep(delay):
        recorded.append(delay)

    monkeypatch.setattr("data_api._http.asyncio.sleep", _sleep)
    return recorded


async def test_request_retries_transport_errors(sleeps):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        if len(calls) == 2:
            raise httpx.RemoteProtocolError("server disconnected", request=request)
        return httpx.Response(200, json={"items": ["a"], "next_cursor": None})

    async with _client(handler) as client:
        assert await client.query_index(None) == ["a"]

    assert len(calls) == 3
    assert len(sleeps) == 2


async def test_request_reraises_the_last_transport_error_after_the_budget(sleeps):
    raised = []

    def handler(request):
        raised.append(httpx.RemoteProtocolError("server disconnected", request=request))
        raise raised[-1]

    async with _client(handler) as client:
        with pytest.raises(httpx.RemoteProtocolError) as exc_info:
            await client.get_entity("e1")

    assert len(raised) == 7
    assert exc_info.value is raised[-1]


async def test_the_retry_budget_is_the_clients_own(sleeps):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    async with DataClient(base_url="http://data-api/v1", retries=1, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_entity("e1")

    assert len(calls) == 2


@pytest.mark.parametrize(
    "pick, expected",
    [(min, [1.0, 2.0, 4.0, 8.0, 15.0, 15.0]), (max, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0])],
    ids=["low", "high"],
)
async def test_backoff_is_jittered_between_half_and_full_delay_and_capped(sleeps, monkeypatch, pick, expected):
    monkeypatch.setattr(random, "uniform", lambda low, high: pick(low, high))

    async with _client(lambda request: httpx.Response(503)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_entity("e1")

    assert sleeps == expected


async def test_request_does_not_resend_after_a_read_timeout(sleeps):
    # A slow query keeps running server-side after the client gives up; a resend would pile on.
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("no answer", request=request)

    async with _client(handler) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.query_index(None)

    assert len(calls) == 1


@pytest.mark.parametrize("error", [httpx.UnsupportedProtocol, httpx.LocalProtocolError])
async def test_request_does_not_retry_a_request_the_client_cannot_send(sleeps, error):
    raised = []

    def handler(request):
        raised.append(error("refused before sending", request=request))
        raise raised[-1]

    async with _client(handler) as client:
        with pytest.raises(error) as exc_info:
            await client.get_entity("e1")

    assert len(raised) == 1
    assert exc_info.value is raised[0]


@pytest.mark.parametrize(
    "error, attempts",
    [
        (httpx.ConnectError, 2),
        (httpx.ConnectTimeout, 2),
        (httpx.PoolTimeout, 2),
        (httpx.RemoteProtocolError, 1),
        (httpx.ReadError, 1),
    ],
)
async def test_create_entity_is_resent_only_when_it_never_reached_the_server(sleeps, error, attempts):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise error("failed", request=request)
        return httpx.Response(200, json={"id": "e1"})

    entity = {"id": "e1", "metadata": []}
    async with _client(handler) as client:
        if attempts == 1:
            with pytest.raises(error):
                await client.create_entity(entity)
        else:
            assert await client.create_entity(entity) == {"id": "e1"}

    assert len(calls) == attempts
