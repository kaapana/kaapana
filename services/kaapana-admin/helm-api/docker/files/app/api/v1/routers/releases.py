from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from app.api.v1.services import release_service
from app.dependencies import AiiClient, Database, HelmClient
from app.schemas import ErrorDetail, Release, ReleaseCreate, ReleaseState

router = APIRouter(tags=["Releases"])

ProjectFilter = Annotated[
    UUID | None, Query(description="Return only the releases of this project. Default: all projects.")
]

RELEASE_NOT_FOUND = {"model": ErrorDetail, "description": "No release with this id exists."}
DATABASE_UNREACHABLE = {"model": ErrorDetail, "description": "The database does not answer."}


@router.get("/releases", responses={status.HTTP_503_SERVICE_UNAVAILABLE: DATABASE_UNREACHABLE})
async def get_releases(db: Database, project_id: ProjectFilter = None) -> list[Release]:
    """Get the stored releases, oldest install first. Reads only the database."""
    return await release_service.get_releases(db, project_id)


@router.get(
    "/releases/{release_id}",
    responses={
        status.HTTP_404_NOT_FOUND: RELEASE_NOT_FOUND,
        status.HTTP_503_SERVICE_UNAVAILABLE: DATABASE_UNREACHABLE,
    },
)
async def get_release(release_id: UUID, db: Database) -> Release:
    """Get one stored release. Reads only the database."""
    return await release_service.get_release(db, release_id)


@router.get(
    "/releases/{release_id}/status",
    responses={
        status.HTTP_404_NOT_FOUND: RELEASE_NOT_FOUND,
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorDetail,
            "description": "Helm or the database gives no answer.",
        },
    },
)
async def get_release_status(release_id: UUID, db: Database, helm: HelmClient) -> ReleaseState:
    """Ask helm for the status of a release.

    The answer does not tell whether the pods of the release run, because helm does not know that.

    While the status is `pending` because of an install, the release cannot be uninstalled.
    """
    return await release_service.get_release_state(db, helm, release_id)


@router.post(
    "/releases",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": ErrorDetail,
            "description": "A parameter is invalid, or helm rejects the release in the dry run. In these cases, "
            "nothing is stored. The answer is also 400 when the cluster does not accept an object at the install. The "
            "release then stays stored if objects of it can exist in the cluster.",
        },
        status.HTTP_409_CONFLICT: {
            "model": ErrorDetail,
            "description": "The chart is not registered or changes during the install, the chart is not "
            "multi_deployable and the project has a release of it, the project does not exist or is archived, or an "
            "object of the release exists already.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "model": ErrorDetail,
            "description": "The stored file of the chart cannot be used.",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorDetail,
            "description": "AII, helm or the database gives no answer, or the install fails for another reason. After "
            "a failed install, the release stays stored if objects of it can exist in the cluster.",
        },
    },
)
async def install_release(request: ReleaseCreate, db: Database, helm: HelmClient, aii: AiiClient) -> Release:
    """Install a registered chart as a release in a project.

    The Helm API checks the request in this order and answers at the first check that fails: the chart
    is registered, the limit of the chart, the parameters against the declarations of the chart, the
    project, the stored file of the chart, a helm dry run, and that the chart is still the same as at the
    start. Installs at the same time cannot exceed the limit either, because the database enforces it.

    The release is stored before helm installs it. If the install fails and helm has no record of the release,
    the release is deleted again. Otherwise objects of it can exist in the cluster, so it stays stored until it
    is uninstalled, and the error names its id. The route does not wait until the objects of the release are
    ready.
    """
    return await release_service.install_release(db, helm, aii, request)


@router.delete(
    "/releases/{release_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: RELEASE_NOT_FOUND,
        status.HTTP_409_CONFLICT: {
            "model": ErrorDetail,
            "description": "Helm has not finished the install. The detail says how many seconds to wait.",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorDetail,
            "description": "Helm or the database gives no answer, or helm does not uninstall the release. The release "
            "stays stored. Send the request again.",
        },
    },
)
async def uninstall_release(release_id: UUID, db: Database, helm: HelmClient) -> None:
    """Uninstall a release and delete it from the database.

    Also removes failed installs and releases of archived projects.

    The route does not wait until the objects of the release are gone from the cluster.
    """
    await release_service.uninstall_release(db, helm, release_id)
