from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app import applications
from app.dependencies import get_db
from app.schemas import Error

router = APIRouter(tags=["Projects"])


@router.put(
    "/projects/{project_id}/enabled-applications/{application_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        403: {"model": Error},
        404: {"model": Error, "description": "The application does not exist."},
    },
)
async def enable_application(project_id: UUID, application_id: str, db: AsyncSession = Depends(get_db)) -> None:
    """Enable an application in a project. Only a kaapana-system-admin may do this.

    An enablement covers all registered versions of the application. Enabling an application
    that is already enabled changes nothing. `GET /applications?project_id=<id>` lists the
    applications that are enabled in a project.
    """
    await applications.enable(db, project_id, application_id)


@router.delete(
    "/projects/{project_id}/enabled-applications/{application_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        403: {"model": Error},
        404: {"model": Error, "description": "The application does not exist."},
    },
)
async def disable_application(project_id: UUID, application_id: str, db: AsyncSession = Depends(get_db)) -> None:
    """Disable an application in a project. Only a kaapana-system-admin may do this.

    Existing releases of the application keep running. Disabling an application that is not
    enabled changes nothing.
    """
    await applications.disable(db, project_id, application_id)
