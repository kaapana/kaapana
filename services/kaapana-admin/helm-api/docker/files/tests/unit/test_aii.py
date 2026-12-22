from uuid import uuid4

import httpx
import pytest
from app.aii import Aii, AiiError, AiiProject

pytestmark = pytest.mark.asyncio

PROJECT_ID = uuid4()
BODY = {
    "id": str(PROJECT_ID),
    "name": "lung-ct",
    "short_id": "12345678",
    "kubernetes_namespace": "site-a-project-12345678",
    "s3_bucket": "project-12345678",
    "is_archived": False,
}


def _aii(handler):
    return Aii("http://aii.test", transport=httpx.MockTransport(handler))


async def test_a_project_is_read_from_aii():
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, json=BODY)

    project = await _aii(handler).get_project(PROJECT_ID)

    assert project == AiiProject(
        name="lung-ct",
        short_id="12345678",
        namespace="site-a-project-12345678",
        bucket="project-12345678",
        is_archived=False,
    )
    assert requested == [f"http://aii.test/projects/{PROJECT_ID}"]


async def test_an_archived_project_is_marked_as_archived():
    body = {**BODY, "is_archived": True}

    project = await _aii(lambda request: httpx.Response(200, json=body)).get_project(PROJECT_ID)

    assert project.is_archived


async def test_a_project_that_aii_does_not_know_has_no_project():
    assert await _aii(lambda request: httpx.Response(404)).get_project(PROJECT_ID) is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={**BODY, "kubernetes_namespace": ""}),
        httpx.Response(200, json={**BODY, "short_id": None}),
        httpx.Response(200, json={key: value for key, value in BODY.items() if key != "s3_bucket"}),
        httpx.Response(200, json={**BODY, "is_archived": None}),
        httpx.Response(200, json={key: value for key, value in BODY.items() if key != "is_archived"}),
    ],
)
async def test_an_answer_of_aii_that_is_not_a_complete_project_is_an_error(response):
    with pytest.raises(AiiError):
        await _aii(lambda request: response).get_project(PROJECT_ID)


async def test_an_unreachable_aii_is_an_error():
    def handler(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(AiiError):
        await _aii(handler).get_project(PROJECT_ID)
