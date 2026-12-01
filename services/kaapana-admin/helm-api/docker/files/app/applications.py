import gzip
import hashlib
import io
import tarfile
import tempfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import yaml
from pydantic import ValidationError
from semver import Version
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import helm, schemas
from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.models import ApplicationVersion, EnabledApplication

CONTENT_FILE = "helm-chart-content.json"
CHART_FOLDER = "chart"
MAX_ENTRIES = 2000
MAX_UNPACKED_BYTES = 32 * 1024 * 1024

PLATFORM_VALUES = "global.kaapana"

# Kaapana sets these values on every deploy. The check of a chart sets placeholders for them,
# because a template that reads one of them cannot be rendered without it.
PLATFORM_VALUE_PLACEHOLDERS = {
    "release": {"id": "00000000-0000-0000-0000-000000000000", "name": "placeholder"},
    "application": {"id": "placeholder", "version": "0.0.0"},
    "project": {"id": "placeholder", "short_id": "placeholder", "namespace": "placeholder", "bucket": "placeholder"},
    "url_path": "/placeholder",
    "hostname": "placeholder.example.org",
    "registry_url": "registry.example.org",
    "pull_policy": "IfNotPresent",
    "image_pull_secret": "placeholder",
    "namespaces": {"services": "services", "admin": "admin"},
    "build_version": "0.0.0",
    "platform_prefix": "",
    "internal_cidrs": [],
}


def _unpack_tar(archive: bytes, directory: Path) -> None:
    too_large = InvalidRequestError(f"The archive unpacks to more than {MAX_UNPACKED_BYTES // 2**20} MiB.")
    try:
        # tarfile loads a long name or a pax header into memory in full, however large it is.
        # The size of the whole tar is therefore limited before tarfile reads it.
        tar_bytes = gzip.GzipFile(fileobj=io.BytesIO(archive)).read(MAX_UNPACKED_BYTES + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise InvalidRequestError(f"The body is not a readable tar.gz archive: {error}") from None
    if len(tar_bytes) > MAX_UNPACKED_BYTES:
        raise too_large

    unpacked_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            for number, member in enumerate(tar, start=1):
                if number > MAX_ENTRIES:
                    raise InvalidRequestError(f"The archive holds more than {MAX_ENTRIES} entries.")
                if member.issym() or member.islnk():
                    raise InvalidRequestError(f"The archive holds the link '{member.name}', and links are not allowed.")
                if not (member.isfile() or member.isdir()):
                    raise InvalidRequestError(
                        f"The archive holds '{member.name}', which is neither a file nor a folder."
                    )
                # A sparse file is small in the tar but unpacks to its full size. The limit on the tar
                # does not catch it, so the sizes of the entries are added up as well.
                unpacked_bytes += member.size
                if unpacked_bytes > MAX_UNPACKED_BYTES:
                    raise too_large
                try:
                    tar.extract(member, directory, filter="data")
                except OSError as error:
                    raise InvalidRequestError(
                        f"The archive cannot be unpacked at '{member.name}': {error.strerror}."
                    ) from None
    except tarfile.FilterError as error:
        raise InvalidRequestError(
            f"The archive holds the path '{error.tarinfo.name}', which leaves the archive."
        ) from None
    except tarfile.TarError as error:
        raise InvalidRequestError(f"The body is not a readable tar.gz archive: {error}") from None


def _unpack(archive: bytes, directory: Path) -> tuple[schemas.HelmChartContent, Path]:
    _unpack_tar(archive, directory)
    content_file = directory / CONTENT_FILE
    chart = directory / CHART_FOLDER
    if not content_file.is_file():
        raise InvalidRequestError(f"The archive holds no file '{CONTENT_FILE}' at its root.")
    if not chart.is_dir():
        raise InvalidRequestError(f"The archive holds no folder '{CHART_FOLDER}' at its root.")
    for entry in sorted(directory.iterdir()):
        if entry.name not in (CONTENT_FILE, CHART_FOLDER):
            raise InvalidRequestError(
                f"The archive holds '{entry.name}' at its root, where only '{CONTENT_FILE}' and "
                f"'{CHART_FOLDER}' are allowed."
            )
    try:
        content = schemas.HelmChartContent.model_validate_json(content_file.read_bytes())
    except ValidationError as error:
        problems = []
        for field_error in error.errors():
            location = ".".join(str(part) for part in field_error["loc"])
            problems.append(f"{location}: {field_error['msg']}" if location else field_error["msg"])
        raise InvalidRequestError(f"The file '{CONTENT_FILE}' is not valid:\n- " + "\n- ".join(problems)) from None
    return content, chart


def _digest(directory: Path) -> str:
    """Returns a sha256 over the content file and all files of the chart.

    Hashing the files instead of the archive avoids different hashes due to the timestamps in an archive.
    """
    digest = hashlib.sha256()

    def add(part: bytes) -> None:
        # Each part is prefixed with its length, so ("ab", "c") and ("a", "bc") hash differently.
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)

    add((directory / CONTENT_FILE).read_bytes())
    chart = directory / CHART_FOLDER
    for relative_path, path in sorted((p.relative_to(chart).as_posix(), p) for p in chart.rglob("*") if p.is_file()):
        add(relative_path.encode())
        with path.open("rb") as file:
            add(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def _exists(values: object, path: str) -> bool:
    for key in path.split("."):
        if not isinstance(values, dict) or key not in values:
            return False
        values = values[key]
    return True


def _parameter_problems(parameters: list[schemas.ParameterDeclaration], values: object) -> list[str]:
    problems = []
    for parameter in parameters:
        chart_value = parameter.chart_value
        # A parent such as `global` is refused too, because setting it would replace the platform values.
        if f"{PLATFORM_VALUES}.".startswith(f"{chart_value}.") or chart_value.startswith(f"{PLATFORM_VALUES}."):
            problems.append(
                f"The parameter '{parameter.key}' sets the chart value '{chart_value}', but everything under "
                f"'{PLATFORM_VALUES}' is set by Kaapana on every deploy."
            )
        elif not _exists(values, chart_value):
            problems.append(
                f"The parameter '{parameter.key}' sets the chart value '{chart_value}', which does not exist in "
                "the values.yaml of the chart."
            )
    return problems


async def _chart_problems(chart: Path, parameters: list[schemas.ParameterDeclaration]) -> list[str]:
    problems = []
    # The file lies next to the chart and not in it, so that it is not part of the digest.
    platform_values = chart.parent / "platform-values.yaml"
    platform_values.write_text(yaml.safe_dump({"global": {"kaapana": PLATFORM_VALUE_PLACEHOLDERS}}))
    lint = await helm.lint(chart, platform_values)
    if not lint.ok:
        problems.append(f"helm lint rejects the chart:\n{lint.message}")
    values_file = chart / "values.yaml"
    try:
        values = yaml.safe_load(values_file.read_text()) if values_file.is_file() else {}
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as error:
        return [*problems, f"The values.yaml of the chart is not valid YAML: {error}"]
    return problems + _parameter_problems(parameters, values)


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
        parsed, chart = _unpack(chart_archive, Path(directory))
        if application_id != parsed.name:
            raise InvalidRequestError("The application id in the path differs from `name` in helm-chart-content.json.")
        if version != parsed.version:
            raise InvalidRequestError("The version in the path differs from `version` in helm-chart-content.json.")
        if not Version.is_valid(version):
            raise InvalidRequestError(f"The version '{version}' is not a semantic version.")
        problems = await _chart_problems(chart, parsed.parameters)
        if problems:
            raise InvalidRequestError(
                "The extension brings a helm-chart content that cannot be registered. Its developer has to fix "
                "these problems:\n- " + "\n- ".join(problems)
            )
        content = parsed.model_dump(mode="json")
        digest = _digest(Path(directory))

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
