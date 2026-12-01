import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from semver import Version
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import charts, schemas
from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.models import ApplicationVersion, EnabledApplication


def _newest_first(versions: list[ApplicationVersion]) -> list[ApplicationVersion]:
    return sorted(versions, key=lambda version: Version.parse(version.version), reverse=True)


async def _versions(db: AsyncSession, application_id: str | None = None) -> list[ApplicationVersion]:
    query = select(ApplicationVersion)
    if application_id is not None:
        query = query.where(ApplicationVersion.application_id == application_id)
    return list((await db.scalars(query)).all())


def _application(versions: list[ApplicationVersion], enabled_project_ids: list[str]) -> schemas.Application:
    newest, *_ = registered = _newest_first(versions)
    content = schemas.HelmChartContent.model_validate(newest.content)
    return schemas.Application(
        id=newest.application_id,
        display_name=content.display_name,
        description=content.description,
        multi_deployable=content.multi_deployable,
        latest_version=newest.version,
        versions=[version.version for version in registered],
        enabled_project_ids=sorted(enabled_project_ids),
    )


class Registered(NamedTuple):
    version: ApplicationVersion
    created: bool


async def register_version(db: AsyncSession, application_id: str, version: str, chart_archive: bytes) -> Registered:
    with tempfile.TemporaryDirectory() as directory:
        parsed, chart = charts.unpack(chart_archive, Path(directory))
        if application_id != parsed.name:
            raise InvalidRequestError("The application id in the path differs from `name` in helm-chart-content.json.")
        if version != parsed.version:
            raise InvalidRequestError("The version in the path differs from `version` in helm-chart-content.json.")
        if not Version.is_valid(version):
            raise InvalidRequestError(f"The version '{version}' is not a semantic version.")
        await charts.validate_chart(chart, parsed.parameters)
        content = parsed.model_dump(mode="json")
        digest = charts.digest_chart(Path(directory))

    new = ApplicationVersion(
        application_id=application_id,
        version=version,
        content=content,
        chart_archive=chart_archive,
        digest=digest,
        registered_at=datetime.now(UTC),
    )
    while True:
        db.add(new)
        try:
            await db.flush()
        except IntegrityError:
            # The version exists already. There is no check before the insert, because a second
            # request could arrive between the check and the insert. The primary key decides
            # which request is first.
            await db.rollback()
            stored = await db.get(ApplicationVersion, (application_id, version))
            if stored is None:
                # The version was deregistered in the meantime, so the insert is tried again.
                continue
            if stored.digest != new.digest:
                raise ConflictError(
                    f"Another content or chart is already registered as version '{version}' of '{application_id}'. "
                    "A changed content or chart needs a new version."
                ) from None
            return Registered(stored, created=False)
        count = await db.scalar(
            select(func.count())
            .select_from(ApplicationVersion)
            .where(ApplicationVersion.application_id == application_id)
        )
        if count == 1:
            # TODO: Is this the wanted behavior ?
            # Removes enablements left over from a deregistered application with the same id.
            await db.execute(delete(EnabledApplication).where(EnabledApplication.application_id == application_id))
        await db.commit()
        return Registered(new, created=True)


async def deregister_version(db: AsyncSession, application_id: str, version: str) -> None:
    await db.execute(
        delete(ApplicationVersion).where(
            ApplicationVersion.application_id == application_id, ApplicationVersion.version == version
        )
    )
    await db.commit()


async def get_version(db: AsyncSession, application_id: str, version: str) -> ApplicationVersion:
    stored = await db.get(ApplicationVersion, (application_id, version))
    if stored is None:
        raise NotFoundError(f"Version '{version}' of the application '{application_id}' does not exist.")
    return stored


async def list_versions(db: AsyncSession, application_id: str) -> list[ApplicationVersion]:
    versions = await _versions(db, application_id)
    if not versions:
        raise NotFoundError(f"The application '{application_id}' does not exist.")
    return _newest_first(versions)


async def list_applications(db: AsyncSession, project_id: str | None = None) -> list[schemas.Application]:
    versions_by_application: dict[str, list[ApplicationVersion]] = {}
    for version in await _versions(db):
        versions_by_application.setdefault(version.application_id, []).append(version)
    projects_by_application: dict[str, list[str]] = {}
    for enabled in (await db.scalars(select(EnabledApplication))).all():
        projects_by_application.setdefault(enabled.application_id, []).append(enabled.project_id)
    return [
        _application(versions, projects_by_application.get(application_id, []))
        for application_id, versions in sorted(versions_by_application.items())
        if project_id is None or project_id in projects_by_application.get(application_id, [])
    ]


async def get_application(db: AsyncSession, application_id: str) -> schemas.Application:
    for application in await list_applications(db):
        if application.id == application_id:
            return application
    raise NotFoundError(f"The application '{application_id}' does not exist.")


async def enable(db: AsyncSession, project_id: str, application_id: str) -> None:
    await get_application(db, application_id)
    if await db.get(EnabledApplication, (project_id, application_id)) is None:
        db.add(EnabledApplication(project_id=project_id, application_id=application_id))
        try:
            await db.commit()
        except IntegrityError:
            # A second request enabled the application at the same time, which is the wanted state.
            await db.rollback()


async def disable(db: AsyncSession, project_id: str, application_id: str) -> None:
    await get_application(db, application_id)
    await db.execute(
        delete(EnabledApplication).where(
            EnabledApplication.project_id == project_id, EnabledApplication.application_id == application_id
        )
    )
    await db.commit()
