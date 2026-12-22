from uuid import uuid4

import httpx
import pytest
from app.aii import Aii, AiiError, AiiProject

pytestmark = pytest.mark.asyncio

PROJECT_ID = uuid4()


def _aii(handler):
    return Aii("http://aii.test", transport=httpx.MockTransport(handler))


async def test_the_namespace_of_a_project_is_read_from_aii():
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, json={"id": str(PROJECT_ID), "kubernetes_namespace": "site-a-project-12345678"})

    project = await _aii(handler).get_project(PROJECT_ID)

    assert project == AiiProject(namespace="site-a-project-12345678", is_archived=False)
    assert requested == [f"http://aii.test/projects/{PROJECT_ID}"]


async def test_an_archived_project_is_marked_as_archived():
    body = {"kubernetes_namespace": "site-a-project-12345678", "is_archived": True}

    project = await _aii(lambda request: httpx.Response(200, json=body)).get_project(PROJECT_ID)

    assert project.is_archived


async def test_a_project_that_aii_does_not_know_has_no_project():
    assert await _aii(lambda request: httpx.Response(404)).get_project(PROJECT_ID) is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={"id": "x"}),
        httpx.Response(200, json={"kubernetes_namespace": ""}),
    ],
)
async def test_an_answer_of_aii_without_a_namespace_is_an_error(response):
    with pytest.raises(AiiError):
        await _aii(lambda request: response).get_project(PROJECT_ID)


async def test_an_unreachable_aii_is_an_error():
    def handler(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(AiiError):
        await _aii(handler).get_project(PROJECT_ID)
