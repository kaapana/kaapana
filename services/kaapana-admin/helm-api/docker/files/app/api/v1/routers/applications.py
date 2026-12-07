from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app import applications
from app.dependencies import get_db
from app.errors import PayloadTooLargeError, UnsupportedMediaTypeError
from app.schemas import Application, ApplicationVersion, Error, HelmChartContent

router = APIRouter(tags=["Applications"])

REGISTRATION_LOCATION = {
    "description": "Path of the version relative to /v1, for example /applications/jupyterlab/versions/4.3.0. "
    "The Extension Manager appends it to its base URL, which ends in /v1.",
    "schema": {"type": "string"},
}

CHART_ARCHIVE_TYPE = "application/gzip"
MAX_CHART_ARCHIVE_BYTES = 2 * 1024 * 1024


async def read_chart_archive(request: Request) -> bytes:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != CHART_ARCHIVE_TYPE:
        raise UnsupportedMediaTypeError(f"The body must be a tar.gz archive sent as '{CHART_ARCHIVE_TYPE}'.")
    archive = bytearray()
    async for chunk in request.stream():
        archive += chunk
        if len(archive) > MAX_CHART_ARCHIVE_BYTES:
            raise PayloadTooLargeError(f"The archive is larger than {MAX_CHART_ARCHIVE_BYTES // 2**20} MiB.")
    return bytes(archive)


@router.get("/applications")
async def list_applications(
    project_id: Annotated[
        UUID | None,
        Query(description="Only applications that are enabled in this project."),
    ] = None,
    db: AsyncSession = Depends(get_db),
) -> list[Application]:
    """List the applications that have at least one registered version.

    Users see each helm-chart content as an application. Its name and description come from its
    newest registered version.

    A kaapana-system-admin sees all applications. Every other user sees only the applications
    that are enabled in at least one project in which they may deploy. Scientists cannot deploy,
    so they see none. The Helm API takes the projects of the caller and the rights in
    them from the access token.
    """
    return await applications.list_applications(db, project_id)


@router.get("/applications/{application_id}", responses={404: {"model": Error}})
async def get_application(application_id: str, db: AsyncSession = Depends(get_db)) -> Application:
    """Get one application with its registered versions."""
    return await applications.get_application(db, application_id)


@router.get("/applications/{application_id}/versions", responses={404: {"model": Error}})
async def list_versions(
    application_id: str,
    include_deregistered: Annotated[
        bool, Query(description="Also list deregistered versions. This has no effect yet.")
    ] = False,
    db: AsyncSession = Depends(get_db),
) -> list[ApplicationVersion]:
    """List the versions of an application, newest first.

    Several versions of one application can be registered at the same time.
    """
    # A deregistered version is deleted for now, so `include_deregistered` changes nothing.
    return await applications.list_versions(db, application_id)


@router.get("/applications/{application_id}/versions/{version}", responses={404: {"model": Error}})
async def get_version(application_id: str, version: str, db: AsyncSession = Depends(get_db)) -> ApplicationVersion:
    """Get one version with its deploy parameters.

    `content.parameters` declares which values a deploy accepts, with their types, limits and
    defaults.
    """
    return await applications.get_version(db, application_id, version)


@router.put(
    "/applications/{application_id}/versions/{version}",
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {CHART_ARCHIVE_TYPE: {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    responses={
        201: {"headers": {"Location": REGISTRATION_LOCATION}},
        200: {
            "model": ApplicationVersion,
            "description": "The same content and chart are already registered under this name and version.",
            "headers": {"Location": REGISTRATION_LOCATION},
        },
        400: {
            "model": Error,
            "description": "The archive, the content or the chart is invalid, or the path differs from the content. "
            "The detail says why, in words meant for the person who installs the extension.",
        },
        409: {
            "model": Error,
            "description": "Another content or chart is already registered under this name and version.",
        },
        413: {"model": Error, "description": "The archive is larger than 2 MiB."},
        415: {"model": Error, "description": "The body is not sent as `application/gzip`."},
    },
)
async def register_version(
    application_id: str,
    version: str,
    chart_archive: Annotated[bytes, Depends(read_chart_archive)],
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> ApplicationVersion:
    """Register a version of a helm-chart content. The Extension Manager calls this when it installs an extension.

    The body is the folder `helm-chart-content` of the extension as a tar.gz archive, sent as
    `application/gzip`. The root of the archive holds what the folder holds:

        helm-chart-content.json
        chart/
            Chart.yaml
            values.yaml
            templates/

    The archive must not be larger than 2 MiB. Its root may hold only `helm-chart-content.json`
    and `chart`. It may hold only files and folders, so no links. It may hold at most 2000 entries
    and unpack to at most 32 MiB. No path may lead out of it.

    The Helm API validates `helm-chart-content.json` against its schema, which
    `/helm-chart-content-schema` serves, and checks the chart with `helm lint`. Every `chart_value`
    of a parameter must exist in `values.yaml` of the chart and must not point into
    `global.kaapana`, where the values of the platform live. `application_id` must equal `name` in
    `helm-chart-content.json`, and `version` must equal its `version`. If a check fails, the route
    answers 400 and says why. A chart that fails its checks is answered with every problem found
    in it.

    The Helm API stores the archive as it was sent, and a digest over the bytes of
    `helm-chart-content.json` and of every file of the chart. A later registration of the same
    version is compared by this digest, not by the bytes of the archive, because two archives of
    the same folder differ in their timestamps. A new version answers 201. Repeating the same
    registration changes nothing and answers 200, so the Extension Manager can retry. A
    registration that differs from the stored one answers 409. To deregister the version, the
    Extension Manager sends DELETE to the path in the `Location` header.

    Registering a version does not change in which projects the application is enabled.
    """
    stored, created = await applications.register_version(db, application_id, version, chart_archive)
    if not created:
        response.status_code = status.HTTP_200_OK
    response.headers["Location"] = f"/applications/{application_id}/versions/{version}"
    return stored


@router.delete(
    "/applications/{application_id}/versions/{version}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def deregister_version(application_id: str, version: str, db: AsyncSession = Depends(get_db)) -> None:
    """Deregister a version. The Extension Manager calls this when it uninstalls the extension.

    The version can no longer be deployed. Its releases keep running and are marked with
    `version_registered: false`. Other versions of the application are not affected. Deleting a
    version that is not registered also answers 204, so the Extension Manager can retry.

    The Helm API does not record which extension registered a version. A caller that
    registers the same version for several extensions must deregister it only when the last of
    them is uninstalled.
    """
    await applications.deregister_version(db, application_id, version)


@router.get("/helm-chart-content-schema")
def get_content_schema() -> dict[str, Any]:
    """Get the JSON schema of `helm-chart-content.json`, which extension developers write."""
    return HelmChartContent.model_json_schema()
