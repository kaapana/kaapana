from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from app.api.v1.routers import NotImplementedYet
from app.schemas import Application, ApplicationVersion, Error, HelmChartContent

router = APIRouter(tags=["Applications"])

REGISTRATION_LOCATION = {
    "description": "Path of the version relative to /v1, e.g. /applications/jupyterlab/versions/4.3.0. "
    "The Extension Manager appends it to its base URL, which ends in /v1.",
    "schema": {"type": "string"},
}

CHART_ARCHIVE_TYPE = "application/gzip"


@router.get("/applications")
def list_applications(
    project_id: Annotated[
        str | None,
        Query(description="Only applications that are enabled in this project."),
    ] = None,
) -> list[Application]:
    """List the applications that have at least one registered version.

    Users see each helm-chart content as an application. Its name and description come from its
    newest registered version.

    A kaapana-system-admin sees all applications. Every other user sees only the applications
    that are enabled in at least one project in which they may deploy. Scientists cannot deploy,
    so they see none. The Helm API takes the projects of the caller and the rights in
    them from the access token.
    """
    raise NotImplementedYet


@router.get("/applications/{application_id}", responses={404: {"model": Error}})
def get_application(application_id: str) -> Application:
    """Get one application with its registered versions."""
    raise NotImplementedYet


@router.get("/applications/{application_id}/versions", responses={404: {"model": Error}})
def list_versions(
    application_id: str,
    include_deregistered: Annotated[
        bool, Query(description="Also list deregistered versions. This has no effect yet.")
    ] = False,
) -> list[ApplicationVersion]:
    """List the versions of an application, newest first.

    Several versions of one application can be registered at the same time.
    """
    raise NotImplementedYet


@router.get("/applications/{application_id}/versions/{version}", responses={404: {"model": Error}})
def get_version(application_id: str, version: str) -> ApplicationVersion:
    """Get one version with its deploy parameters.

    `content.parameters` declares which values a deploy accepts, with their types, limits and
    defaults.
    """
    raise NotImplementedYet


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
def register_version(application_id: str, version: str) -> ApplicationVersion:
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
    `/helm-chart-content-schema` serves. `application_id` must equal `name` in
    `helm-chart-content.json`, and `version` must equal its `version`. If a check fails, the route
    answers 400 and says why.

    The Helm API stores the archive as it was sent, and a digest over the bytes of
    `helm-chart-content.json` and of every file of the chart. A later registration of the same
    version is compared by this digest, not by the bytes of the archive, because two archives of
    the same folder differ in their timestamps. A new version answers 201. Repeating the same
    registration changes nothing and answers 200, so the Extension Manager can retry. A
    registration that differs from the stored one answers 409. To deregister the version, the
    Extension Manager sends DELETE to the path in the `Location` header.

    A newly registered application is disabled in all projects.
    """
    raise NotImplementedYet


@router.delete(
    "/applications/{application_id}/versions/{version}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def deregister_version(application_id: str, version: str) -> None:
    """Deregister a version. The Extension Manager calls this when it uninstalls the extension.

    The version can no longer be deployed. Its releases keep running and are marked with
    `version_registered: false`. Other versions of the application are not affected. Deleting a
    version that is not registered also answers 204, so the Extension Manager can retry.

    The Helm API does not record which extension registered a version. A caller that
    registers the same version for several extensions must deregister it only when the last of
    them is uninstalled.
    """
    raise NotImplementedYet


@router.get("/helm-chart-content-schema")
def get_content_schema() -> dict[str, Any]:
    """Get the JSON schema of `helm-chart-content.json`, which extension developers write."""
    return HelmChartContent.model_json_schema()
