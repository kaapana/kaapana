import asyncio
import json
import logging
import re

import httpx
import pytest
import tokens
from app.main import app
from conftest import (
    BUSY,
    CHANGED,
    ENTITY,
    MULTIPART,
    PROJECT,
    SERIES,
    STUDY,
    UNSERVABLE,
    UNTRUSTED,
    instance,
    retrieved,
    series_entity,
)
from fastapi.testclient import TestClient

_USER = tokens.headers(tokens.token(read=[PROJECT]))
_BASE = f"/studies/{STUDY}/series/{SERIES}"
_OTHER, _THIRD = "0b6e3c1d-5f2a-4c7e-8d90-1a2b3c4d5e6f", "7d4e5f60-1a2b-4c3d-9e8f-a0b1c2d3e4f5"
_QUERY = ("POST", "/v1/entities/query")
_ROUTES = [
    "",
    "/metadata",
    "/instances",
    "/instances/1.2.3.1",
    "/instances/1.2.3.1/metadata",
    "/instances/1.2.3.1/frames/1,2",
    "/instances/1.2.3.1/bulkdata/7FE00010",
    "/instances/1.2.3.1/rendered",
]
_STREAMED = {
    "": "",
    "/instances/1.2.3.1": "instances/1.2.3.1",
    "/instances/1.2.3.1/frames/1,2": "instances/1.2.3.1/frames/1,2",
    "/instances/1.2.3.1/bulkdata/00400275/0/00420011": "instances/1.2.3.1/bulkdata/00400275/0/00420011",
    "/instances/1.2.3.1/rendered": "instances/1.2.3.1/rendered",
}
_NOT_FOUND = (404, f"No series {SERIES} in study {STUDY}")


@pytest.fixture(autouse=True)
def series(data_api, storage_api) -> None:
    data_api.entities = [series_entity()]


def _get(route: str, headers=_USER, **kwargs) -> httpx.Response:
    return TestClient(app).get(f"{_BASE}{route}", headers=headers, **kwargs)


def _storage_paths(storage_api) -> list:
    return [request.url.path for request in storage_api.requests]


@pytest.mark.parametrize("route", _ROUTES)
def test_every_route_needs_a_token_and_calls_no_service_without_one(storage_api, data_api, route) -> None:
    response = _get(route, headers={})

    assert response.status_code == 401
    assert storage_api.requests == data_api.requests == []


@pytest.mark.parametrize(
    "path, detail",
    [
        (f"/studies/1..2/series/{SERIES}/metadata", "Invalid StudyInstanceUID '1..2'"),
        (f"/studies/{STUDY}/series/{'1.' * 32}1/instances", f"Invalid SeriesInstanceUID '{'1.' * 32}1'"),
        (f"/studies/{STUDY}/series/a.b", "Invalid SeriesInstanceUID 'a.b'"),
        (f"{_BASE}/instances/1.2.x", "Invalid SOPInstanceUID '1.2.x'"),
        (f"{_BASE}/instances/1.2.3./metadata", "Invalid SOPInstanceUID '1.2.3.'"),
        (f"{_BASE}/instances/1.2.3.1/frames/0", "Invalid frame list '0'"),
        (f"{_BASE}/instances/1.2.3.1/frames/1,,2", "Invalid frame list '1,,2'"),
        (f"{_BASE}/instances/1.2.3.1/frames/1-2", "Invalid frame list '1-2'"),
        (f"{_BASE}/instances/1.2.3.1/bulkdata/7FE0%2F..%2Fx", "Invalid bulk data path '7FE0/../x'"),
        (f"{_BASE}/instances/1.2.3.1/bulkdata/7FE0//1", "Invalid bulk data path '7FE0//1'"),
        (f"{_BASE}/instances/1.2.3.1/bulkdata/7FE0%3Fx", "Invalid bulk data path '7FE0?x'"),
        (f"{_BASE}/instances/1..3/rendered", "Invalid SOPInstanceUID '1..3'"),
    ],
)
def test_an_invalid_path_part_is_400_before_any_call(storage_api, data_api, path, detail) -> None:
    response = TestClient(app).get(path, headers=_USER)

    assert (response.status_code, response.json()["detail"]) == (400, detail)
    assert storage_api.requests == data_api.requests == []


def test_the_series_is_found_by_its_identifier_with_only_its_search_record(storage_api, data_api) -> None:
    response = _get("/metadata")

    assert response.status_code == 200
    [query] = data_api.requests
    assert json.loads(query.content) == {
        "where": {
            "type": "filter",
            "field": "alternative_identifiers",
            "op": "contains",
            "value": f"dicom-series:{SERIES}",
        },
        "limit": 100,
        "metadata_keys": ["dicomweb"],
    }
    assert _storage_paths(storage_api) == [f"/v1/entities/{ENTITY}/dicom/metadata"]


@pytest.mark.parametrize(
    "entities",
    [[], [series_entity(study="1.2.826.0.1.9")], [series_entity(record=False)]],
    ids=["unknown-or-unreadable", "other-study", "no-search-record"],
)
@pytest.mark.parametrize("route", _ROUTES)
def test_a_series_that_cannot_be_resolved_is_the_same_404_on_every_route(
    storage_api, data_api, entities, route
) -> None:
    data_api.entities = entities

    response = _get(route)

    assert (response.status_code, response.json()["detail"]) == _NOT_FOUND
    assert storage_api.requests == []


def test_of_several_entities_of_the_series_the_oldest_of_the_study_is_read_across_pages(storage_api, data_api) -> None:
    data_api.entities = [series_entity(_OTHER, study="1.2.826.0.1.9"), series_entity(), series_entity(_THIRD)]
    data_api.page_size = 1

    for _ in range(2):
        assert _get("/instances/1.2.3.1").content == retrieved("instances/1.2.3.1")

    assert _storage_paths(storage_api) == [f"/v1/entities/{ENTITY}/dicom/instances/1.2.3.1"] * 2
    assert [json.loads(request.content).get("cursor") for request in data_api.requests] == [None, _OTHER] * 2


def test_every_request_resolves_anew(storage_api, data_api) -> None:
    assert _get("/metadata").status_code == 200
    data_api.entities = []

    assert (_get("/metadata").status_code, len(data_api.requests)) == (404, 2)


@pytest.mark.parametrize("route", _ROUTES)
def test_the_callers_token_and_project_reach_both_services(storage_api, data_api, route) -> None:
    token = tokens.token(read=[PROJECT])

    assert _get(route, headers=tokens.headers(token, PROJECT)).status_code == 200
    sent = data_api.requests + storage_api.requests
    assert {request.url.host for request in sent} == {"data-api.services.svc", "storage-api.services.svc"}
    assert {(request.headers["authorization"], request.headers["project"]) for request in sent} == {
        (f"Bearer {token}", f'{{"id": "{PROJECT}"}}')
    }


@pytest.mark.parametrize("route", ["/instances", "/instances/1.2.3.1"])
def test_storage_api_is_given_an_hour_for_an_answer_but_not_two_minutes_of_silence(storage_api, route) -> None:
    assert _get(route).status_code == 200
    [request] = storage_api.requests
    assert request.extensions["timeout"] == {"connect": 10, "read": 120, "write": 3600, "pool": 3600}


async def test_interleaved_requests_on_the_shared_client_each_send_their_own_token_and_project(
    storage_api, data_api
) -> None:
    first, second = tokens.token(read=[PROJECT]), tokens.token(read=[PROJECT], write=[PROJECT])
    for fake in (data_api, storage_api):

        async def together(request: httpx.Request, handle=fake.handle, both=asyncio.Barrier(2)) -> httpx.Response:
            await both.wait()
            return handle(request)

        fake.handle = together

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as client:
        answers = await asyncio.gather(
            client.get(f"{_BASE}/instances/1.2.3.1/frames/1", headers=tokens.headers(first, PROJECT)),
            client.get(f"{_BASE}/instances/1.2.3.1/frames/1", headers=tokens.headers(second)),
        )

    assert [answer.status_code for answer in answers] == [200, 200]
    sent = [
        (request.url.host, request.headers["authorization"], request.headers.get("project"))
        for request in data_api.requests + storage_api.requests
    ]
    assert sorted(sent) == sorted(
        (host, f"Bearer {token}", project)
        for host in ("data-api.services.svc", "storage-api.services.svc")
        for token, project in ((first, f'{{"id": "{PROJECT}"}}'), (second, None))
    )


def test_no_cookie_an_answer_sets_goes_with_a_later_request(storage_api, data_api) -> None:
    for fake in (data_api, storage_api):

        def setting(request: httpx.Request, handle=fake.handle) -> httpx.Response:
            response = handle(request)
            response.headers["set-cookie"] = "session=first-caller; Path=/"
            return response

        fake.handle = setting

    for headers in (tokens.headers(tokens.token(read=[PROJECT]), PROJECT), _USER):
        assert _get(_STREAMED_ROUTE, headers=headers).status_code == 200

    assert [request.headers.get("cookie") for request in data_api.requests + storage_api.requests] == [None] * 4


def test_the_app_shares_one_client_while_it_serves() -> None:
    from app import upstream

    with TestClient(app):
        shared = upstream._http
        assert not shared.is_closed

    assert (shared.is_closed, upstream._http) == (True, None)


async def test_without_the_lifespan_each_request_builds_its_own_clients_and_one_warning_says_so(
    monkeypatch, caplog
) -> None:
    from app import upstream
    from app.auth import Access
    from app.storage import StorageApi

    monkeypatch.setattr(upstream, "_http", None)
    monkeypatch.setattr(upstream, "_unshared_warned", False)

    with caplog.at_level(logging.WARNING, logger="app.upstream"):
        data = [upstream._data(Access("tok", None)) for _ in range(2)]
        storage = StorageApi(Access("tok", None))

    assert [type(client._client) for client in [*data, storage]] == [httpx.AsyncClient] * 3
    assert [record.getMessage() for record in caplog.records] == [
        "No shared HTTP client, as the app's lifespan did not run: every request builds its own"
    ]
    for client in data:
        await client.aclose()
    async with storage:
        pass
    assert storage._client.is_closed


@pytest.mark.parametrize("route, path", _STREAMED.items())
def test_a_retrieve_streams_storage_apis_answer_with_its_media_type(storage_api, route, path) -> None:
    response = _get(route)

    assert response.status_code == 200
    assert response.content == retrieved(path)
    assert response.headers["content-type"] == MULTIPART
    assert {name: response.headers[name] for name in UNTRUSTED} == UNTRUSTED
    assert _storage_paths(storage_api) == [f"/v1/entities/{ENTITY}/dicom" + (f"/{path}" if path else "")]


def test_the_callers_accept_reaches_storage_api(storage_api) -> None:
    accept = 'multipart/related; type="image/jls"; transfer-syntax=1.2.840.10008.1.2.4.80'

    assert _get("/instances/1.2.3.1/frames/1", headers={**_USER, "Accept": accept}).status_code == 200
    assert storage_api.requests[0].headers["accept"] == accept


def test_a_rendered_instance_is_passed_on_as_sent_but_not_the_rendering_parameters(storage_api) -> None:
    png = b"\x89PNG\r\n\x1a\n"

    def handle(request: httpx.Request) -> httpx.Response:
        storage_api.requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "image/png", **UNTRUSTED}, content=png)

    storage_api.handle = handle

    response = _get(
        "/instances/1.2.3.1/rendered",
        headers={**_USER, "Accept": "image/png"},
        params={"viewport": "512,512", "window": "40,400,linear", "quality": "90"},
    )

    assert (response.status_code, response.headers["content-type"], response.content) == (200, "image/png", png)
    assert {name: response.headers[name] for name in UNTRUSTED} == UNTRUSTED
    [request] = storage_api.requests
    assert (request.url.path, request.url.query, request.headers["accept"]) == (
        f"/v1/entities/{ENTITY}/dicom/instances/1.2.3.1/rendered",
        b"",
        "image/png",
    )


def test_no_accept_reaches_storage_api_if_the_caller_sent_none(storage_api) -> None:
    client = TestClient(app)
    del client.headers["accept"]

    assert client.get(_BASE, headers=_USER).status_code == 200
    assert "accept" not in storage_api.requests[0].headers


def _scope(route: str) -> dict:
    """A request to the service directly, as uvicorn gives it."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"{_BASE}{route}",
        "raw_path": f"{_BASE}{route}".encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(name.lower().encode(), value.encode()) for name, value in {**_USER, "host": "x"}.items()],
        "client": ("127.0.0.1", 40000),
        "server": ("x", 80),
    }


class _Upstream(httpx.AsyncByteStream):
    """A storage-api body that sends ``first``, then the rest once ``go`` is set; ``closed`` tells whether it was
    closed."""

    def __init__(self, rest: bytes = b"") -> None:
        self.go = asyncio.Event()
        self.rest = rest
        self.closed = False

    async def __aiter__(self):
        yield b"first"
        await self.go.wait()
        yield self.rest

    async def aclose(self) -> None:
        self.closed = True


def _answer(storage_api, upstream: _Upstream) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        storage_api.requests.append(request)
        return httpx.Response(200, headers={"Content-Type": MULTIPART, **UNTRUSTED}, stream=upstream)

    storage_api.handle = handle


@pytest.mark.parametrize(
    "route",
    ["", "/instances/1.2.3.1/rendered", "/metadata", "/instances/1.2.3.1/metadata"],
    ids=["series", "rendered", "metadata", "instance-metadata"],
)
async def test_a_retrieve_passes_each_part_on_as_it_arrives_and_then_closes_storage_api(storage_api, route) -> None:
    upstream = _Upstream(b"second")
    _answer(storage_api, upstream)
    received, sent = [], []

    async def receive() -> dict:
        received.append(True)
        if len(received) == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    async def send(message: dict) -> None:
        sent.append(message)
        if message.get("body") == b"first":
            upstream.go.set()

    # Buffering would wait for "second", which comes only once "first" has been sent.
    await asyncio.wait_for(app(_scope(route), receive, send), 5)

    assert sent[0]["status"] == 200
    assert [message["body"] for message in sent[1:]] == [b"first", b"second", b""]
    assert upstream.closed


async def test_a_client_that_leaves_early_closes_storage_apis_answer(storage_api) -> None:
    upstream = _Upstream()
    _answer(storage_api, upstream)
    left = asyncio.Event()
    received = []

    async def receive() -> dict:
        received.append(True)
        if len(received) == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        if message.get("body") == b"first":
            left.set()

    await asyncio.wait_for(app(_scope("/instances/1.2.3.1"), receive, send), 5)

    assert upstream.closed
    assert not upstream.go.is_set()


_JSON_ROUTE, _STREAMED_ROUTE = "/instances/1.2.3.1/metadata", "/instances/1.2.3.1/frames/1"


_NO_INSTANCE = f"No instance 1.2.3.1 in series {SERIES} of study {STUDY}"
_MISSING = {route: _NO_INSTANCE if route.startswith("/instances/") else _NOT_FOUND[1] for route in _ROUTES}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "refusal, answer",
    [
        ((400, f"Invalid locator of entity {ENTITY}"), (400, "storage-api answered 400")),
        ((403, f"DATA_READ is not granted in project {PROJECT}"), (403, "Not allowed to read the data of this series")),
        ((404, f"Entity {ENTITY} has no location"), (404, None)),
        ((404, b"<html>Not Found</html>"), (404, None)),
        ((406, "The PACS answers in none of the media types of Accept: x"),) * 2,
        ((501, "DICOM reads from a store of type 'nfs' are not supported yet"),) * 2,
        ((501, "Rendering is not available for a series stored as files"),) * 2,
        ((422, [{"loc": ["path", "entity_id"], "msg": "bad"}]), (422, "storage-api answered 422")),
        ((422, "Data API answered 422"), (422, "storage-api answered 422")),
        (UNSERVABLE, UNSERVABLE),
        (CHANGED, (409, "An instance changed while it was read; send the request again")),
        ((500, "Traceback (most recent call last)"), (502, "storage-api answered 500")),
        ((502, "DICOMweb endpoint unreachable"), (502, "storage-api answered 502")),
    ],
    ids=[
        "invalid",
        "no-right",
        "no-location",
        "no-json",
        "not-acceptable",
        "not-implemented",
        "not-rendered",
        "list-detail",
        "other-422",
        "unservable-file",
        "changed-while-read",
        "failure",
        "pacs-down",
    ],
)
def test_a_storage_api_refusal_keeps_its_status_with_a_fixed_detail_but_for_406_501_and_an_unservable_file(
    storage_api, route, refusal, answer
) -> None:
    storage_api.refusal = refusal

    response = _get(route)

    assert (response.status_code, response.json()["detail"]) == (answer[0], answer[1] or _MISSING[route])
    assert response.headers["content-type"] == "application/json"
    assert len(storage_api.requests) == (2 if refusal[0] in (500, 502) else 1)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("headers", [{}, {"Retry-After": "30"}], ids=["plain", "retry-after"])
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429, 500, 503])
def test_no_refusal_names_an_entity_or_a_project(storage_api, route, headers, status) -> None:
    storage_api.refusal = (status, f"Entity {ENTITY} of project {PROJECT} refused", headers)

    answers = [
        _get(route),
        TestClient(app).get(f"/studies/{STUDY}/series/1.2.9{route}", headers=_USER),
        TestClient(app).get(f"/studies/{STUDY}/series/a.b{route}", headers=_USER),
    ]

    assert [answer.status_code >= 400 for answer in answers] == [True] * 3
    assert [_UUID.search(answer.text) for answer in answers] == [None] * 3


@pytest.mark.parametrize("route", [_JSON_ROUTE, _STREAMED_ROUTE])
def test_an_unavailable_storage_api_is_resent_once_then_502(storage_api, route) -> None:
    storage_api.refusal = (503, "busy")

    response = _get(route)

    assert (response.status_code, response.json()["detail"]) == (502, "storage-api answered 503")
    assert len(storage_api.requests) == 2


@pytest.mark.parametrize("route", _ROUTES)
def test_a_busy_storage_api_is_503_with_its_retry_after_and_not_resent(storage_api, route) -> None:
    storage_api.refusal = BUSY

    response = _get(route)

    assert (response.status_code, response.json()["detail"]) == (
        503,
        "storage-api is busy; send the request again after Retry-After",
    )
    assert response.headers["retry-after"] == "30"
    assert len(storage_api.requests) == 1


@pytest.mark.parametrize("route", [_JSON_ROUTE, _STREAMED_ROUTE])
@pytest.mark.parametrize("error, sent", [(httpx.ConnectError, 2), (httpx.ReadTimeout, 1)])
def test_an_unreachable_storage_api_is_502_resent_once_unless_it_was_too_slow(storage_api, route, error, sent) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        storage_api.requests.append(request)
        raise error("no answer", request=request)

    storage_api.handle = unreachable

    response = _get(route)

    assert (response.status_code, response.json()["detail"]) == (502, "storage-api unreachable")
    assert len(storage_api.requests) == sent


@pytest.mark.parametrize(
    "refusal, answer",
    [
        ((403, "METADATA_READ is not granted in project p"), (403, "METADATA_READ is not granted in project p")),
        ((503, "busy"), (502, "data-api answered 503")),
    ],
)
def test_a_data_api_refusal_or_failure_is_passed_on_and_storage_api_not_called(
    storage_api, data_api, refusal, answer
) -> None:
    data_api.refusals[_QUERY] = refusal

    response = _get(_STREAMED_ROUTE)

    assert (response.status_code, response.json()["detail"]) == answer
    assert storage_api.requests == []


def _with_urls(storage_api) -> None:
    """Gives the first instance a BulkDataURI and a RetrieveURL at the top and in a sequence, and URLs a PACS or a
    stored file may hold."""
    storage_api.headers["1.2.3.1"].update(
        {
            "00081190": {"vr": "UR", "Value": ["instances/1.2.3.1"]},
            "7FE00010": {"vr": "OW", "BulkDataURI": "instances/1.2.3.1/bulkdata/7FE00010"},
            "00400275": {
                "vr": "SQ",
                "Value": [
                    {
                        "00420011": {"vr": "OB", "BulkDataURI": "instances/1.2.3.1/bulkdata/00400275/0/00420011"},
                        "00081199": {
                            "vr": "SQ",
                            "Value": [{"00081190": {"vr": "UR", "Value": ["instances/1.2.3.2/frames/1,2"]}}],
                        },
                    }
                ],
            },
            "00281201": {"vr": "OW", "BulkDataURI": f"/v1/entities/{ENTITY}/dicom/instances/1.2.3.1/bulkdata/1"},
            "00281202": {"vr": "OW", "BulkDataURI": "instances/1.2.3.1/../../locations"},
            "00281203": {"vr": "OW", "BulkDataURI": "http://dcm4chee/rs/studies/1/series/2/instances/3"},
            "00281204": {"vr": "OW", "BulkDataURI": None},
        }
    )
    storage_api.instances[0]["00081190"] = {"vr": "UR", "Value": ["instances/1.2.3.1", f"/v1/entities/{ENTITY}/x"]}


def _urls(series_url: str) -> dict:
    """The URLs ``_with_urls`` gives, as a client of the series at ``series_url`` must receive them."""
    return {
        "00081190": {"vr": "UR", "Value": [f"{series_url}/instances/1.2.3.1"]},
        "7FE00010": {"vr": "OW", "BulkDataURI": f"{series_url}/instances/1.2.3.1/bulkdata/7FE00010"},
        "00400275": {
            "vr": "SQ",
            "Value": [
                {
                    "00420011": {
                        "vr": "OB",
                        "BulkDataURI": f"{series_url}/instances/1.2.3.1/bulkdata/00400275/0/00420011",
                    },
                    "00081199": {
                        "vr": "SQ",
                        "Value": [{"00081190": {"vr": "UR", "Value": [f"{series_url}/instances/1.2.3.2/frames/1,2"]}}],
                    },
                }
            ],
        },
        "00281201": {"vr": "OW"},
        "00281202": {"vr": "OW"},
        "00281203": {"vr": "OW"},
        "00281204": {"vr": "OW"},
    }


_GATEWAY = [("X-Forwarded-Prefix", "/dicomweb-api")]
_PROJECT_GATEWAY = [("X-Forwarded-Prefix", f"/project/{PROJECT[:8]}"), ("X-Forwarded-Prefix", "/dicomweb-api")]


@pytest.mark.parametrize(
    "forwarded, project, series_url",
    [
        (_GATEWAY, None, f"/dicomweb-api{_BASE}"),
        (_PROJECT_GATEWAY, PROJECT, f"/project/{PROJECT}/dicomweb-api{_BASE}"),
        ([], None, f"http://dicomweb-api.services.svc{_BASE}"),
        ([], PROJECT, f"http://dicomweb-api.services.svc{_BASE}"),
    ],
    ids=["gateway", "gateway-project", "direct", "direct-project"],
)
@pytest.mark.parametrize("route", ["/metadata", "/instances/1.2.3.1/metadata", "/instances"])
def test_the_urls_in_an_answer_lead_to_this_service_for_whoever_asked(
    storage_api, forwarded, project, series_url, route
) -> None:
    _with_urls(storage_api)
    # uvicorn's --root-path puts the root path before the path it receives.
    client = TestClient(app, base_url="http://dicomweb-api.services.svc", root_path="/dicomweb-api")

    response = client.get(
        f"/dicomweb-api{_BASE}{route}",
        headers=[*tokens.headers(tokens.token(read=[PROJECT]), project).items(), *forwarded],
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/dicom+json"
    answer = response.json()
    if route == "/instances":
        assert answer[0]["00081190"] == {"vr": "UR", "Value": [f"{series_url}/instances/1.2.3.1"]}
    else:
        expected = _urls(series_url)
        assert {tag: answer[0][tag] for tag in expected} == expected
    assert ENTITY not in response.text and "/v1/" not in response.text and "dcm4chee" not in response.text
    [request] = storage_api.requests
    assert request.url.params["url_prefix"] == f"{series_url}/"


@pytest.mark.parametrize("route", ["/metadata", "/instances/1.2.3.1/metadata"])
def test_no_retrieve_url_a_file_exported_from_a_pacs_holds_reaches_the_caller(storage_api, route) -> None:
    pacs = "http://dcm4chee-service.services.svc:8080/dcm4chee-arc/aets/KAAPANA/rs/studies/9.9/series/9.9.9"
    storage_api.headers["1.2.3.1"].update(
        {
            "00081190": {"vr": "UR", "Value": [f"{pacs}/instances/1.2.3.1"]},
            "00081115": {"vr": "SQ", "Value": [{"00081190": {"vr": "UR", "Value": [pacs]}}]},
            "7FE00010": {"vr": "OW", "BulkDataURI": "instances/1.2.3.1"},
        }
    )

    response = _get(route)

    assert response.status_code == 200
    answer = response.json()[0]
    assert (answer["00081190"], answer["00081115"]) == (
        {"vr": "UR"},
        {"vr": "SQ", "Value": [{"00081190": {"vr": "UR"}}]},
    )
    assert answer["7FE00010"] == {"vr": "OW", "BulkDataURI": f"http://testserver{_BASE}/instances/1.2.3.1"}
    assert "dcm4chee" not in response.text


@pytest.mark.parametrize("route, path", [("/metadata", "metadata"), (_JSON_ROUTE, _JSON_ROUTE.removeprefix("/"))])
def test_metadata_is_storage_apis_dicom_json_passed_on_as_sent(storage_api, route, path) -> None:
    body = b'[ {"00080018": {"vr": "UI", "Value": ["1.2.3.1"]}} ]'

    def handle(request: httpx.Request) -> httpx.Response:
        storage_api.requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "application/dicom+json"}, content=body)

    storage_api.handle = handle

    response = _get(route, headers={**_USER, "Accept": "application/dicom+json"})

    assert (response.status_code, response.headers["content-type"], response.content) == (
        200,
        "application/dicom+json",
        body,
    )
    assert "content-disposition" not in response.headers
    [request] = storage_api.requests
    assert (request.url.path, dict(request.url.params)) == (
        f"/v1/entities/{ENTITY}/dicom/{path}",
        {"url_prefix": f"http://testserver{_BASE}/"},
    )
    assert "accept" not in request.headers


def test_a_series_metadata_answer_is_every_instances_header(storage_api) -> None:
    response = _get("/metadata")

    assert [dataset["00080018"]["Value"] for dataset in response.json()] == [["1.2.3.1"], ["1.2.3.2"]]


_CT, _SEG = "1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.5.1.4.1.1.66.4"


def _instances(storage_api) -> None:
    storage_api.instances = [instance("1.2.3.1", 1), instance("1.2.3.2", "2"), instance("1.2.3.3", 3)]
    for entry, sop_class in zip(storage_api.instances, (_CT, _CT, _SEG)):
        entry["00080016"] = {"vr": "UI", "Value": [sop_class]}


@pytest.mark.parametrize(
    "query, found",
    [
        ("", ["1.2.3.1", "1.2.3.2", "1.2.3.3"]),
        ("SOPInstanceUID=1.2.3.2", ["1.2.3.2"]),
        ("00080018=1.2.3.1,1.2.3.3", ["1.2.3.1", "1.2.3.3"]),
        ("00080018=1.2.3.1%5C1.2.3.3", ["1.2.3.1", "1.2.3.3"]),
        ("SOPInstanceUID=1.2.3.1&SOPInstanceUID=1.2.3.2", ["1.2.3.1", "1.2.3.2"]),
        ("SOPInstanceUID=", ["1.2.3.1", "1.2.3.2", "1.2.3.3"]),
        ("InstanceNumber=2", ["1.2.3.2"]),
        ("00200013=3", ["1.2.3.3"]),
        (f"SOPClassUID={_SEG}", ["1.2.3.3"]),
        (f"00080016={_CT}&InstanceNumber=1", ["1.2.3.1"]),
        ("offset=1", ["1.2.3.2", "1.2.3.3"]),
        ("limit=1&offset=1", ["1.2.3.2"]),
        (f"SOPClassUID={_CT}&limit=1", ["1.2.3.1"]),
        ("includefield=00080016&includefield=all&fuzzymatching=true", ["1.2.3.1", "1.2.3.2", "1.2.3.3"]),
    ],
)
def test_an_instance_search_matches_and_pages(storage_api, query, found) -> None:
    _instances(storage_api)

    response = _get(f"/instances?{query}")

    assert response.status_code == 200
    assert [entry["00080018"]["Value"][0] for entry in response.json()] == found


@pytest.mark.parametrize(
    "query",
    [
        "SOPInstanceUID=1.2.9",
        "InstanceNumber=7",
        f"SOPClassUID={_SEG}&InstanceNumber=1",
        "offset=3",
        "offset=999999999",
    ],
)
def test_an_instance_search_that_matches_nothing_is_204(storage_api, query) -> None:
    _instances(storage_api)

    response = _get(f"/instances?{query}")

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "query, detail",
    [
        ("PatientID=P-001", "Unsupported query parameter 'PatientID'"),
        ("0020000D=1.2", "Unsupported query parameter '0020000D'"),
        ("sopinstanceuid=1.2", "Unsupported query parameter 'sopinstanceuid'"),
        ("limit=-1", "Invalid limit '-1'"),
        ("offset=x", "Invalid offset 'x'"),
        ("limit=1000000000", "Invalid limit '1000000000'"),
        (f"offset={'9' * 5000}", f"Invalid offset '{'9' * 5000}'"),
        ("InstanceNumber=one", "Invalid InstanceNumber 'one'"),
        (f"InstanceNumber={'9' * 5000}", f"Invalid InstanceNumber '{'9' * 5000}'"),
    ],
    ids=[
        "other-attribute",
        "other-tag",
        "lowercase",
        "negative",
        "no-number",
        "10-digits",
        "5000-digits",
        "word",
        "huge",
    ],
)
def test_an_instance_search_with_an_unsupported_or_invalid_parameter_is_400_before_any_call(
    storage_api, data_api, query, detail
) -> None:
    response = _get(f"/instances?{query}")

    assert (response.status_code, response.json()["detail"]) == (400, detail)
    assert storage_api.requests == data_api.requests == []


def test_an_instance_without_a_matched_attribute_matches_none_of_its_values(storage_api) -> None:
    _instances(storage_api)
    del storage_api.instances[0]["00080016"]
    storage_api.instances[1]["00200013"] = {"vr": "IS"}

    response = _get(f"/instances?SOPClassUID={_CT},{_SEG}&InstanceNumber=1,2,3")

    assert [entry["00080018"]["Value"][0] for entry in response.json()] == ["1.2.3.3"]


def test_every_found_instance_names_its_study_and_series(storage_api) -> None:
    storage_api.instances[1]["0020000E"] = {"vr": "UI", "Value": [SERIES]}

    answer = _get("/instances").json()

    assert [(entry["0020000D"], entry["0020000E"]) for entry in answer] == [
        ({"vr": "UI", "Value": [STUDY]}, {"vr": "UI", "Value": [SERIES]})
    ] * 2


def test_a_series_storage_api_finds_empty_is_404_not_204(storage_api) -> None:
    storage_api.instances = []

    response = _get("/instances")

    assert (response.status_code, response.json()["detail"]) == _NOT_FOUND


@pytest.mark.parametrize(
    "route",
    [
        "/",
        "/metadata/",
        "/instances/",
        "/instances/1.2.3.1/",
        "/instances/1.2.3.1/metadata/",
        "/instances/1.2.3.1/frames/1/",
    ],
)
def test_a_trailing_slash_is_a_plain_404_not_a_redirect_that_would_drop_the_gateway_prefix(
    storage_api, data_api, route
) -> None:
    response = TestClient(app, follow_redirects=False).get(f"{_BASE}{route}", headers=_USER)

    assert response.status_code == 404
    assert "location" not in response.headers
    assert storage_api.requests == data_api.requests == []


def test_health_keeps_its_path() -> None:
    client = TestClient(app, follow_redirects=False)

    assert client.get("/health").status_code == 200
    assert client.get("/health/").status_code == 404
