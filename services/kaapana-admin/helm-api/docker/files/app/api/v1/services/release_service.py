import asyncio
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.aii import Aii, AiiError, AiiProject
from app.api.v1.services.errors import (
    ChartChangedError,
    ChartNotRegisteredError,
    ConflictError,
    InstallFailedError,
    InstallRunningError,
    InvalidObjectError,
    InvalidReleaseError,
    ProjectArchivedError,
    ProjectNotFoundError,
    ReleaseLimitReachedError,
    ReleaseNotFoundError,
    StoredChartError,
    UninstallFailedError,
    UpstreamError,
)
from app.config import settings
from app.helm import Helm, HelmError, HelmFailureReason, HelmReleaseState, HelmReleaseStatus
from app.helm_values import (
    ChartValues,
    ProjectValues,
    ReleaseValues,
    build_values,
    get_legacy_values,
    get_platform_values,
    write_values_file,
)
from app.models import Chart
from app.models import Release as ReleaseRow
from app.parameters import InvalidParametersError, check_values
from app.schemas import HelmChartContent, ParameterValue, Release, ReleaseCreate, ReleaseState, ReleaseStatus
from app.utils.chart_files import CHART_FOLDER_NAME, unpack_chart_file
from app.utils.tar_files import InvalidTarFileError

# Helm allows 53 characters for the name of a release. The hyphen and the part of the release id need 9 of them.
MAX_CHART_NAME_LENGTH = 44

RELEASE_STATUSES = {
    HelmReleaseStatus.UNKNOWN: ReleaseStatus.UNKNOWN,
    HelmReleaseStatus.DEPLOYED: ReleaseStatus.DEPLOYED,
    HelmReleaseStatus.UNINSTALLED: ReleaseStatus.UNINSTALLING,
    HelmReleaseStatus.SUPERSEDED: ReleaseStatus.UNKNOWN,
    HelmReleaseStatus.FAILED: ReleaseStatus.FAILED,
    HelmReleaseStatus.UNINSTALLING: ReleaseStatus.UNINSTALLING,
    HelmReleaseStatus.PENDING_INSTALL: ReleaseStatus.FAILED,
    HelmReleaseStatus.PENDING_UPGRADE: ReleaseStatus.PENDING,
    HelmReleaseStatus.PENDING_ROLLBACK: ReleaseStatus.PENDING,
}


async def get_releases(db: AsyncSession, project_id: UUID | None) -> list[Release]:
    releases = await crud.get_releases(db, project_id)
    return [Release.model_validate(release, from_attributes=True) for release in releases]


async def get_release(db: AsyncSession, release_id: UUID) -> Release:
    release = await _get_stored_release(db, release_id)
    return Release.model_validate(release, from_attributes=True)


async def get_release_state(db: AsyncSession, helm: Helm, release_id: UUID) -> ReleaseState:
    async with db.begin():
        release = await _get_stored_release(db, release_id)

    state = await helm.status(release.helm_release_name, release.namespace)
    if state is None and not await crud.release_exists(db, release.id):
        raise ReleaseNotFoundError(release.id)
    return ReleaseState(status=_get_status(release, state))


async def install_release(db: AsyncSession, helm: Helm, aii: Aii, request: ReleaseCreate) -> Release:
    # Helm can take minutes, so the database connection is given back before AII and helm are called.
    async with db.begin():
        chart, content = await _get_chart_below_limit(db, request)
    chart_values = _check_values(content, request.parameters)

    project = await _get_active_project(aii, request.project_id)
    release = _new_release(request, content, project)
    values = _build_values(release, content, project, chart_values)

    with tempfile.TemporaryDirectory() as temp_dir:
        unpack_dir = Path(temp_dir)
        await _unpack(chart, unpack_dir)
        chart_dir = unpack_dir / CHART_FOLDER_NAME
        values_file = write_values_file(unpack_dir, values)

        await _dry_run(helm, release, chart_dir, values_file)
        await _store(db, release, chart)
        await _install(db, helm, release, chart_dir, values_file)

    return Release.model_validate(release, from_attributes=True)


async def uninstall_release(db: AsyncSession, helm: Helm, release_id: UUID) -> None:
    async with db.begin():
        release = await _get_stored_release(db, release_id)

    try:
        state = await helm.status(release.helm_release_name, release.namespace)
        _check_install_has_ended(release, state)
        uninstall = await helm.uninstall(release.helm_release_name, release.namespace)
    except HelmError as error:
        raise UninstallFailedError(release.id, str(error)) from None
    if not uninstall.ok:
        raise UninstallFailedError(release.id, uninstall.message)

    async with db.begin():
        await crud.delete_release(db, release.id)


async def _get_stored_release(db: AsyncSession, release_id: UUID) -> ReleaseRow:
    release = await crud.get_release(db, release_id)
    if release is None:
        raise ReleaseNotFoundError(release_id)
    return release


def _check_install_has_ended(release: ReleaseRow, state: HelmReleaseState | None) -> None:
    """Refuse the uninstall until the install has ended.

    An earlier uninstall leaves a release in the cluster that the Helm API does not know.
    """
    remaining = _remaining_install_time(release, state)
    if remaining:
        raise InstallRunningError(release.id, remaining)


def _get_status(release: ReleaseRow, state: HelmReleaseState | None) -> ReleaseStatus:
    """An install that helm still reports as pending after its longest time was interrupted, so it has failed."""
    if _remaining_install_time(release, state):
        return ReleaseStatus.PENDING
    if state is None:
        return ReleaseStatus.MISSING
    return RELEASE_STATUSES[state.status]


def _remaining_install_time(release: ReleaseRow, state: HelmReleaseState | None) -> timedelta:
    """The time that the install of a release can still take at most. It is zero when the install has ended.

    A release is stored before helm installs it, so helm may not know a release whose install runs.
    """
    if state is not None and state.status is not HelmReleaseStatus.PENDING_INSTALL:
        return timedelta(0)
    return max(release.installed_at + _longest_install() - datetime.now(UTC), timedelta(0))


def _longest_install() -> timedelta:
    """Sum of the time limits of all helm calls in one install."""
    return timedelta(seconds=settings.HELM_CHANGE_TIMEOUT_S + settings.HELM_GRACE_S + 2 * settings.HELM_CHECK_TIMEOUT_S)


async def _get_chart_below_limit(db: AsyncSession, request: ReleaseCreate) -> tuple[Chart, HelmChartContent]:
    chart = await crud.get_chart_with_archive(db, request.chart_id)
    if chart is None:
        raise ChartNotRegisteredError(request.chart_id)
    content = HelmChartContent.model_validate(chart.content)
    # The database enforces the limit when the release is stored. This check only refuses the request earlier,
    # before AII and helm are called.
    if not content.multi_deployable and await crud.project_has_chart(db, request.project_id, request.chart_id):
        raise ReleaseLimitReachedError(request.chart_id)
    return chart, content


def _check_values(content: HelmChartContent, parameters: dict[str, ParameterValue]) -> dict[str, ParameterValue]:
    try:
        return check_values(content, parameters)
    except InvalidParametersError as error:
        raise InvalidReleaseError(str(error)) from None


async def _get_active_project(aii: Aii, project_id: UUID) -> AiiProject:
    try:
        project = await aii.get_project(project_id)
    except AiiError as error:
        raise UpstreamError(str(error)) from None
    if project is None:
        raise ProjectNotFoundError(project_id)
    if project.is_archived:
        raise ProjectArchivedError(project_id)
    return project


def _helm_release_name(content_name: str, release_id: UUID) -> str:
    return f"{content_name[:MAX_CHART_NAME_LENGTH].rstrip('-')}-{release_id.hex[:8]}"


def _new_release(request: ReleaseCreate, content: HelmChartContent, project: AiiProject) -> ReleaseRow:
    release_id = uuid4()
    return ReleaseRow(
        id=release_id,
        chart_id=request.chart_id,
        name=request.name,
        helm_release_name=_helm_release_name(content.name, release_id),
        namespace=project.namespace,
        parameters=request.parameters,
        installed_at=datetime.now(UTC),
        project_id=request.project_id,
        multi_deployable=content.multi_deployable,
    )


def _build_values(
    release: ReleaseRow, content: HelmChartContent, project: AiiProject, chart_values: dict[str, ParameterValue]
) -> dict:
    project_values = ProjectValues(
        id=str(release.project_id), short_id=project.short_id, namespace=project.namespace, bucket=project.bucket
    )
    platform_values = get_platform_values(
        ReleaseValues(id=str(release.id), name=release.name),
        release.helm_release_name,
        ChartValues(id=release.chart_id, version=content.version),
        project_values,
    )
    return build_values(chart_values, platform_values, get_legacy_values(project_values, project.name))


async def _unpack(chart: Chart, unpack_dir: Path) -> None:
    try:
        await asyncio.to_thread(unpack_chart_file, chart.chart_archive, unpack_dir)
    except InvalidTarFileError as error:
        raise StoredChartError(chart.id, str(error)) from None


async def _dry_run(helm: Helm, release: ReleaseRow, chart_dir: Path, values_file: Path) -> None:
    try:
        dry_run = await helm.dry_run(release.helm_release_name, chart_dir, release.namespace, values_file=values_file)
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


async def _store(db: AsyncSession, release: ReleaseRow, chart: Chart) -> None:
    try:
        async with db.begin():
            # Without the lock, another request could replace the chart between this check and the insert.
            if not await crud.lock_chart(db, chart):
                raise ChartChangedError(chart.id)
            await crud.create_release(db, release)
    except IntegrityError:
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
        async with db.begin():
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
