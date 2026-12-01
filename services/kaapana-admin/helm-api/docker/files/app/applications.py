import tempfile
from datetime import UTC, datetime
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from typing import NamedTuple

from semver import Version
from sqlalchemy import delete, exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import charts, schemas
from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.models import ApplicationVersion, EnabledApplication


def _newest_first(versions: list[ApplicationVersion]) -> list[ApplicationVersion]:
    # The database cannot order semantic versions, so the versions are ordered here.
    return sorted(versions, key=lambda version: Version.parse(version.version), reverse=True)


def _describe_application(versions: list[ApplicationVersion], enabled_project_ids: list[str]) -> schemas.Application:
    newest, *_ = versions = _newest_first(versions)
    content = schemas.HelmChartContent.model_validate(newest.content)
    return schemas.Application(
        id=newest.application_id,
        display_name=content.display_name,
        description=content.description,
        multi_deployable=content.multi_deployable,
        latest_version=newest.version,
        versions=[version.version for version in versions],
        enabled_project_ids=enabled_project_ids,
    )


async def _require_application(db: AsyncSession, application_id: str) -> None:
    if not await db.scalar(select(exists().where(ApplicationVersion.application_id == application_id))):
        raise NotFoundError(f"The application '{application_id}' does not exist.")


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
            # The primary key refused the insert, so this version is already registered. There is no
            # lookup before the insert, because a second request could arrive between the two.
            await db.rollback()
            stored = await db.get(ApplicationVersion, (application_id, version))
            if stored is None:
                # The version was deregistered in the meantime, so the insert is tried again.
                continue
            if stored.digest != digest:
                raise ConflictError(
                    f"Another content or chart is already registered as version '{version}' of '{application_id}'. "
                    "A changed content or chart needs a new version."
                ) from None
            return Registered(stored, created=False)

        # The version of this request is inserted already, so the query looks for any other version.
        is_new_application = not await db.scalar(
            select(
                exists().where(
                    ApplicationVersion.application_id == application_id, ApplicationVersion.version != version
                )
            )
        )
        if is_new_application:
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
    versions = await db.scalars(select(ApplicationVersion).where(ApplicationVersion.application_id == application_id))
    if not (versions := versions.all()):
        raise NotFoundError(f"The application '{application_id}' does not exist.")
    return _newest_first(versions)


async def get_application(db: AsyncSession, application_id: str) -> schemas.Application:
    versions = await list_versions(db, application_id)
    enabled_project_ids = await db.scalars(
        select(EnabledApplication.project_id)
        .where(EnabledApplication.application_id == application_id)
        .order_by(EnabledApplication.project_id)
    )
    return _describe_application(versions, list(enabled_project_ids))


async def list_applications(db: AsyncSession, project_id: str | None = None) -> list[schemas.Application]:
    versions = select(ApplicationVersion).order_by(ApplicationVersion.application_id)
    enabled_applications = select(EnabledApplication).order_by(
        EnabledApplication.application_id, EnabledApplication.project_id
    )
    if project_id is not None:
        enabled_in_project = select(EnabledApplication.application_id).where(
            EnabledApplication.project_id == project_id
        )
        versions = versions.where(ApplicationVersion.application_id.in_(enabled_in_project))
        enabled_applications = enabled_applications.where(EnabledApplication.application_id.in_(enabled_in_project))
    enabled_project_ids = {
        application_id: [enabled.project_id for enabled in group]
        for application_id, group in groupby(await db.scalars(enabled_applications), key=attrgetter("application_id"))
    }
    return [
        _describe_application(list(group), enabled_project_ids.get(application_id, []))
        for application_id, group in groupby(await db.scalars(versions), key=attrgetter("application_id"))
    ]


async def enable(db: AsyncSession, project_id: str, application_id: str) -> None:
    await _require_application(db, application_id)
    await db.merge(EnabledApplication(project_id=project_id, application_id=application_id))
    try:
        await db.commit()
    except IntegrityError:
        # A second request inserted the row at the same moment, which is the wanted state.
        await db.rollback()


async def disable(db: AsyncSession, project_id: str, application_id: str) -> None:
    await _require_application(db, application_id)
    await db.execute(
        delete(EnabledApplication).where(
            EnabledApplication.project_id == project_id, EnabledApplication.application_id == application_id
        )
    )
    await db.commit()
