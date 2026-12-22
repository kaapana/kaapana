from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.aii import Aii
from app.api.v1.services import release_service
from app.dependencies import get_aii, get_db, get_helm
from app.helm import Helm
from app.schemas import ErrorDetail, Release, ReleaseCreate

router = APIRouter(tags=["Releases"])

Database = Annotated[AsyncSession, Depends(get_db)]
HelmClient = Annotated[Helm, Depends(get_helm)]
AiiClient = Annotated[Aii, Depends(get_aii)]


@router.post(
    "/releases",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_201_CREATED: {
            "headers": {"Location": {"description": "The path of the release.", "schema": {"type": "string"}}}
        },
        status.HTTP_400_BAD_REQUEST: {
            "model": ErrorDetail,
            "description": "A parameter is invalid, or helm rejects the dry run. Nothing is stored.",
        },
        status.HTTP_404_NOT_FOUND: {"model": ErrorDetail, "description": "No project with this id exists."},
        status.HTTP_409_CONFLICT: {
            "model": ErrorDetail,
            "description": "The chart is not registered, the chart is not multi_deployable and the project has a "
            "release of it, or the project is archived.",
        },
        status.HTTP_502_BAD_GATEWAY: {
            "model": ErrorDetail,
            "description": "AII cannot be read, helm cannot run the dry run, or the install fails. After a failed "
            "install, the release stays stored if objects of it can exist in the cluster.",
        },
    },
)
async def install_release(
    request: ReleaseCreate, response: Response, db: Database, helm: HelmClient, aii: AiiClient
) -> Release:
    """Install a registered chart as a release in a project.

    The Helm API checks the request in this order and answers at the first check that fails: the chart
    is registered, the limit of the chart, the parameters against the declarations of the chart, the
    project, and a helm dry run. Installs at the same time cannot exceed the limit either, because
    the database enforces it.

    The release is stored before helm installs it. If the install fails and helm has no record of the release,
    the release is deleted again. Otherwise objects of it can exist in the cluster, so it stays stored until it
    is uninstalled, and the error names its id. The route does not wait until the objects of the release are
    ready.
    """
    release = await release_service.install_release(db, helm, aii, request)
    response.headers["Location"] = f"/v1/releases/{release.id}"
    return release
