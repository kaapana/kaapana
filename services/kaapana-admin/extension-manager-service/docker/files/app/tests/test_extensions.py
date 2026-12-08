import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from v1.routers.installation.background_jobs import install_extension_background_task
from v1.services.database import crud, database
from v1.services.database.models import ContentStatus, ExtensionStatus


@pytest.mark.asyncio
async def test_read_extensions(client: AsyncClient):
    response = await client.get("/extensions")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_read_uninstall_extension_404(client: AsyncClient):
    response = await client.get(f"/extensions/{uuid4()}")
    assert response.status_code == 404

    response = await client.post(f"/extensions/{uuid4()}/uninstall")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_post_repo_read_extensions_install_extension(client: AsyncClient, mocked_installer):
    response = await client.post(
        "/repositories",
        json={
            "name": "Test Repository",
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    assert response.status_code == 201
    assert response.headers.get("Location").startswith("/repositories/")
    location = response.headers["Location"]

    response = await client.get(location)
    assert response.status_code == 200
    repository_id = response.json()["id"]

    response = await client.get(location + "/extensions")
    assert response.status_code == 200
    tag = response.json()[0]

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 201
    extension_location = response.headers["Location"]

    response = await client.get(extension_location)
    assert response.status_code == 200
    assert response.json()["tag"] == tag
    assert response.json()["repository_id"] == repository_id
    assert response.json()["status"] == "installed"
    assert response.json()["contents"][0]["applied_version"] == "0.0.0"


@pytest.mark.asyncio
async def test_post_repo_read_extensions_install_extension_uninstall_extension(
    client: AsyncClient, session: AsyncSession, mocked_installer
):
    response = await client.post(
        "/repositories",
        json={
            "name": "Test Repository",
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    assert response.status_code == 201
    assert response.headers.get("Location").startswith("/repositories/")
    location = response.headers["Location"]

    response = await client.get(location)
    assert response.status_code == 200
    repository_id = response.json()["id"]

    response = await client.get(location + "/extensions")
    assert response.status_code == 200
    tag = response.json()[0]

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 201
    extension_location = response.headers["Location"]

    response = await client.get(extension_location)
    extension = response.json()
    assert response.status_code == 200
    assert extension["tag"] == tag
    assert extension["repository_id"] == repository_id
    assert extension["status"] == "installed"
    db_extension = await crud.get_extension(session, extension_id=UUID(extension["id"]))
    assert db_extension is not None
    content_ids = [content.id for content in db_extension.contents]
    response = await client.post(extension_location + "/uninstall")
    assert response.status_code == 202

    response = await client.get(extension_location)
    assert response.status_code == 404

    ### Check that database entries were deleted
    db_extension = await crud.get_extension(session, extension_id=UUID(extension["id"]))
    assert db_extension is None

    for id in content_ids:
        assert await crud.get_content(session=session, content_id=id) is None


async def _install_from_new_repository(client: AsyncClient, name: str = "Test Repository"):
    response = await client.post(
        "/repositories",
        json={
            "name": name,
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    assert response.status_code == 201
    repository_location = response.headers["Location"]
    repository_id = repository_location.split("/")[-1]

    response = await client.get(repository_location + "/extensions")
    tag = response.json()[0]

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 201
    return repository_location, repository_id, tag, response.headers["Location"]


@pytest.mark.asyncio
async def test_extension_keeps_the_name_and_url_of_its_repository(client: AsyncClient, mocked_installer):
    repository_location, _, _, extension_location = await _install_from_new_repository(client)

    response = await client.get(extension_location)
    assert response.json()["repository_name"] == "Test Repository"
    assert response.json()["repository_url"] == "https://example.com/oci"

    response = await client.put(repository_location, json={"name": "Renamed Repository"})
    assert response.status_code == 200

    response = await client.get(extension_location)
    assert response.json()["repository_name"] == "Renamed Repository"


@pytest.mark.asyncio
async def test_delete_repository_detaches_its_installed_extensions(client: AsyncClient, mocked_installer, monkeypatch):
    async def fast_sleep(seconds):
        pass

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    repository_location, repository_id, tag, extension_location = await _install_from_new_repository(client)

    response = await client.delete(repository_location)
    assert response.status_code == 204
    mocked_installer.uninstall_content.assert_not_awaited()

    response = await client.get(extension_location)
    assert response.status_code == 200
    extension = response.json()
    assert extension["repository_id"] is None
    assert extension["repository_name"] == "Test Repository"
    assert extension["repository_url"] == "https://example.com/oci"
    assert extension["status"] == "installed"

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 404

    response = await client.post(
        "/repositories",
        json={
            "name": "Same URL",
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    same_url_repository_id = response.headers["Location"].split("/")[-1]
    response = await client.get(extension_location)
    assert response.json()["repository_id"] is None

    response = await client.post(f"/extensions/install?repository_id={same_url_repository_id}&tag={tag}")
    assert response.status_code == 409
    assert "from the repository Test Repository, which was removed" in response.json()["detail"]

    response = await client.post(extension_location + "/uninstall")
    assert response.status_code == 202
    mocked_installer.uninstall_content.assert_awaited()

    response = await client.get(extension_location)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_download_whose_repository_was_removed_fails_and_can_be_uninstalled(
    client: AsyncClient, session: AsyncSession, mocked_installer, monkeypatch
):
    async def fast_sleep(seconds):
        pass

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    response = await client.post(
        "/repositories",
        json={
            "name": "Test Repository",
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    repository_location = response.headers["Location"]
    db_repository = await crud.get_registered_repository(session, UUID(repository_location.split("/")[-1]))
    db_extension = await crud.create_extension(
        session,
        repository=db_repository,
        tag="downloading",
        manifest={
            "id": str(uuid4()),
            "name": "downloading",
            "displayName": "Downloading",
            "description": "An extension.",
            "maturity": "stable",
            "version": "1.0.0",
            "contents": [],
            "dependencies": [],
        },
    )

    response = await client.delete(repository_location)
    assert response.status_code == 204

    await install_extension_background_task(db_extension.id)

    async with database.async_session() as fresh_session:
        detached = await crud.get_extension(fresh_session, extension_id=db_extension.id)
    assert detached.repository_id is None
    assert detached.status == crud.ExtensionStatus.PULLING_FAILED

    response = await client.post(f"/extensions/{db_extension.id}/uninstall")
    assert response.status_code == 202


async def _register_repository(client: AsyncClient) -> tuple[str, str]:
    response = await client.post(
        "/repositories",
        json={
            "name": "Test Repository",
            "description": "",
            "username": "test",
            "password": "test",
            "repository_url": "https://example.com/oci",
        },
    )
    assert response.status_code == 201
    location = response.headers["Location"]
    repository_id = (await client.get(location)).json()["id"]
    tag = (await client.get(location + "/extensions")).json()[0]
    return repository_id, tag


@pytest.mark.asyncio
async def test_extension_can_be_installed_again_right_after_uninstall(client: AsyncClient, mocked_installer):
    repository_id, tag = await _register_repository(client)

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 201
    response = await asyncio.wait_for(client.post(response.headers["Location"] + "/uninstall"), timeout=5)
    assert response.status_code == 202

    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    assert response.status_code == 201
    response = await client.get(response.headers["Location"])
    assert response.json()["status"] == "installed"


@pytest.mark.asyncio
async def test_failed_uninstall_keeps_the_extension(client: AsyncClient, mocked_installer):
    repository_id, tag = await _register_repository(client)
    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    extension_location = response.headers["Location"]
    mocked_installer.uninstall_content.side_effect = RuntimeError("workflow API unavailable")

    with pytest.raises(ExceptionGroup):
        await client.post(extension_location + "/uninstall")

    response = await client.get(extension_location)
    assert response.status_code == 200
    assert response.json()["status"] == "uninstalling_failed"
    assert [content["status"] for content in response.json()["contents"]] == ["uninstallation_failed"]


@pytest.mark.asyncio
async def test_uninstall_interrupted_before_the_delete_can_be_retried(
    client: AsyncClient, session: AsyncSession, mocked_installer
):
    repository_id, tag = await _register_repository(client)
    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    extension_location = response.headers["Location"]
    db_extension = await crud.get_extension(session, extension_id=UUID(extension_location.split("/")[-1]))
    assert db_extension is not None
    db_extension.status = ExtensionStatus.UNINSTALLING
    for content in db_extension.contents:
        content.status = ContentStatus.UNINSTALLED
    await session.commit()
    mocked_installer.uninstall_content.reset_mock()

    response = await client.post(extension_location + "/uninstall")
    assert response.status_code == 202

    response = await client.get(extension_location)
    assert response.status_code == 404
    mocked_installer.uninstall_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_extension_another_job_marked_failed_is_not_deleted(
    client: AsyncClient, session: AsyncSession, mocked_installer
):
    repository_id, tag = await _register_repository(client)
    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    extension_id = UUID(response.headers["Location"].split("/")[-1])
    db_extension = await crud.get_extension(session, extension_id=extension_id)
    assert db_extension is not None
    db_extension.status = ExtensionStatus.UNINSTALLING
    for content in db_extension.contents:
        content.status = ContentStatus.UNINSTALLED
    await session.commit()

    async with database.async_session() as other_session:
        await crud.update_extension(
            other_session, extension_id=extension_id, status=ExtensionStatus.UNINSTALLING_FAILED
        )

    with pytest.raises(Exception, match="was not deleted"):
        await crud.delete_extension(session, extension_id=extension_id)

    async with database.async_session() as other_session:
        db_extension = await crud.get_extension(other_session, extension_id=extension_id)
    assert db_extension is not None
    assert db_extension.status is ExtensionStatus.UNINSTALLING_FAILED


@pytest.mark.asyncio
async def test_a_failed_delete_marks_the_uninstall_failed(client: AsyncClient, mocked_installer, monkeypatch):
    repository_id, tag = await _register_repository(client)
    response = await client.post(f"/extensions/install?repository_id={repository_id}&tag={tag}")
    extension_location = response.headers["Location"]
    monkeypatch.setattr(crud, "delete_extension", AsyncMock(side_effect=RuntimeError("database unavailable")))

    with pytest.raises(RuntimeError):
        await client.post(extension_location + "/uninstall")

    response = await client.get(extension_location)
    assert response.status_code == 200
    assert response.json()["status"] == "uninstalling_failed"
