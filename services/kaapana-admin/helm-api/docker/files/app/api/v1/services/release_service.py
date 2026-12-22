import asyncio
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import yaml
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.aii import Aii, AiiError, AiiProject
from app.api.v1.services import release_validation
from app.api.v1.services.chart_validation import CHART_FOLDER_NAME, unpack_chart_file
from app.api.v1.services.errors import (
    ChartNotRegisteredError,
    ConflictError,
    InstallFailedError,
    InvalidChartError,
    InvalidObjectError,
    InvalidReleaseError,
    ProjectArchivedError,
    ProjectNotFoundError,
    ReleaseLimitReachedError,
    StoredChartError,
    UpstreamError,
)
from app.helm import Helm, HelmError, HelmFailureReason
from app.models import Release as ReleaseRow
from app.schemas import HelmChartContent, ParameterValue, Release, ReleaseCreate

VALUES_FILE_NAME = "release-values.yaml"
MAX_CHART_NAME_LENGTH = 44


async def install_release(db: AsyncSession, helm: Helm, aii: Aii, request: ReleaseCreate) -> Release:
    chart = await crud.get_chart_with_archive(db, request.chart_id)
    if chart is None:
        raise ChartNotRegisteredError(request.chart_id)
    content = HelmChartContent.model_validate(chart.content)
    chart_archive = chart.chart_archive

    # The database enforces the limit when the release is stored. This check only refuses the request earlier,
    # before AII and helm are called.
    if not content.multi_deployable and await crud.project_has_chart(db, request.project_id, request.chart_id):
        raise ReleaseLimitReachedError(request.chart_id)
    chart_values = release_validation.validate_parameters(content, request.parameters)
    await _release_connection(db)

    namespace = await _get_namespace(aii, request)
    release_id = uuid4()
    helm_release_name = _helm_release_name(content.name, release_id)
    values = _build_values(chart_values, release_id, request, namespace)

    with tempfile.TemporaryDirectory() as temp_dir:
        unpack_dir = Path(temp_dir)
        try:
            await asyncio.to_thread(unpack_chart_file, chart_archive, unpack_dir)
        except InvalidChartError as error:
            raise StoredChartError(request.chart_id, str(error)) from None
        chart_dir = unpack_dir / CHART_FOLDER_NAME
        values_file = unpack_dir / VALUES_FILE_NAME
        values_file.write_text(yaml.safe_dump(values))

        await _dry_run(helm, helm_release_name, chart_dir, namespace, values_file)
        release = ReleaseRow(
            id=release_id,
            chart_id=request.chart_id,
            name=request.name,
            helm_release_name=helm_release_name,
            namespace=namespace,
            parameters=request.parameters,
            installed_at=datetime.now(UTC),
            project_id=request.project_id,
            multi_deployable=content.multi_deployable,
        )
        await _store(db, release)
        await _install(db, helm, release, chart_dir, values_file)

    return _to_release(release)


async def _release_connection(db: AsyncSession) -> None:
    await db.rollback()


async def _get_namespace(aii: Aii, request: ReleaseCreate) -> str:
    try:
        project: AiiProject | None = await aii.get_project(request.project_id)
    except AiiError as error:
        raise UpstreamError(str(error)) from None
    if project is None:
        raise ProjectNotFoundError(request.project_id)
    if project.is_archived:
        raise ProjectArchivedError(request.project_id)
    return project.namespace


def _helm_release_name(content_name: str, release_id: UUID) -> str:
    return f"{content_name[:MAX_CHART_NAME_LENGTH].rstrip('-')}-{release_id.hex[:8]}"


def _build_values(
    chart_values: dict[str, ParameterValue], release_id: UUID, request: ReleaseCreate, namespace: str
) -> dict:
    values: dict = {}
    for dotted_path, value in chart_values.items():
        *parents, key = dotted_path.split(".")
        node = values
        for parent in parents:
            if not isinstance(node.get(parent), dict):
                node[parent] = {}
            node = node[parent]
        node[key] = value

    platform_values = {
        "release": {"id": str(release_id), "name": request.name},
        "project": {"id": str(request.project_id), "namespace": namespace},
    }
    values["global"] = {
        **(values["global"] if isinstance(values.get("global"), dict) else {}),
        "kaapana": platform_values,
    }
    return values


async def _dry_run(helm: Helm, helm_release_name: str, chart_dir: Path, namespace: str, values_file: Path) -> None:
    try:
        dry_run = await helm.dry_run(helm_release_name, chart_dir, namespace, values_file=values_file)
    except HelmError as error:
        raise UpstreamError(f"helm cannot run the dry run: {error}") from None
    if dry_run.ok:
        return

    message = _without_path(dry_run.message, chart_dir.parent)
    match dry_run.reason:
        # An error in a template has the reason UNKNOWN. The parameters of the request can cause such an error.
        case HelmFailureReason.INVALID_VALUES | HelmFailureReason.INVALID_OBJECT | HelmFailureReason.UNKNOWN:
            raise InvalidReleaseError(f"helm rejects the release:\n{message}")
        case HelmFailureReason.OBJECT_EXISTS:
            raise ConflictError(f"The release has an object that exists already:\n{message}")
        case _:
            raise UpstreamError(f"helm cannot check the release:\n{message}")


async def _store(db: AsyncSession, release: ReleaseRow) -> None:
    try:
        await crud.create_release(db, release)
    except IntegrityError:
        await db.rollback()
        if await crud.get_chart(db, release.chart_id) is None:
            raise ChartNotRegisteredError(release.chart_id) from None
        if not release.multi_deployable and await crud.project_has_chart(db, release.project_id, release.chart_id):
            raise ReleaseLimitReachedError(release.chart_id) from None
        raise


async def _install(db: AsyncSession, helm: Helm, release: ReleaseRow, chart_dir: Path, values_file: Path) -> None:
    """Install a stored release with helm.

    A failed install can leave objects in the cluster. The release then stays stored, so that the user can find
    and uninstall it. The service does not uninstall it, because other applications can already use its objects.
    """
    try:
        install = await helm.install(release.helm_release_name, chart_dir, release.namespace, values_file=values_file)
    except HelmError as error:
        raise InstallFailedError(release.id, str(error)) from None
    if install.ok:
        return

    message = _without_path(install.message, chart_dir.parent)
    # The dry run of helm does not send the objects to the cluster, so only the install finds a wrong object.
    is_object_invalid = install.reason is HelmFailureReason.INVALID_OBJECT
    if await _is_unknown_to_helm(helm, release):
        await crud.delete_release(db, release.id)
        error = InvalidReleaseError if is_object_invalid else UpstreamError
        raise error(f"helm does not install the release:\n{message}")
    if is_object_invalid:
        raise InvalidObjectError(release.id, message)
    raise InstallFailedError(release.id, message)


async def _is_unknown_to_helm(helm: Helm, release: ReleaseRow) -> bool:
    # Helm records a release before it creates the objects of its templates, so without a record there are none.
    try:
        return await helm.status(release.helm_release_name, release.namespace) is None
    except HelmError:
        return False


def _without_path(message: str, unpack_dir: Path) -> str:
    return message.replace(f"{unpack_dir}/", "")


def _to_release(release: ReleaseRow) -> Release:
    return Release(
        id=release.id,
        chart_id=release.chart_id,
        name=release.name,
        helm_release_name=release.helm_release_name,
        namespace=release.namespace,
        parameters=release.parameters,
        installed_at=release.installed_at,
        project_id=release.project_id,
    )
