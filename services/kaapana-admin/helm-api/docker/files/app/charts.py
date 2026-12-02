import gzip
import hashlib
import io
import tarfile
import tempfile
import zlib
from pathlib import Path

import yaml
from pydantic import ValidationError

from app import helm, schemas
from app.errors import InvalidRequestError

CONTENT_FILE = "helm-chart-content.json"
CHART_FOLDER = "chart"
MAX_ENTRIES = 2000
MAX_UNPACKED_BYTES = 32 * 1024 * 1024

PLATFORM_VALUES_KEY = "global.kaapana"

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


def unpack(archive: bytes, directory: Path) -> tuple[schemas.HelmChartContent, Path]:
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


def digest_chart(directory: Path) -> str:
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


def _has_path(values: object, path: str) -> bool:
    for key in path.split("."):
        if not isinstance(values, dict) or key not in values:
            return False
        values = values[key]
    return True


def _overlaps_platform_values(chart_value: str) -> bool:
    contains_them = f"{PLATFORM_VALUES_KEY}.".startswith(f"{chart_value}.")
    lies_below_them = chart_value.startswith(f"{PLATFORM_VALUES_KEY}.")
    return contains_them or lies_below_them


def _check_parameters(parameters: list[schemas.ParameterDeclaration], values: object) -> list[str]:
    problems = []
    for parameter in parameters:
        chart_value = parameter.chart_value
        if _overlaps_platform_values(chart_value):
            problems.append(
                f"The parameter '{parameter.key}' sets the chart value '{chart_value}', but everything under "
                f"'{PLATFORM_VALUES_KEY}' is set by Kaapana on every deploy."
            )
        elif not _has_path(values, chart_value):
            problems.append(
                f"The parameter '{parameter.key}' sets the chart value '{chart_value}', which does not exist in "
                "the values.yaml of the chart."
            )
    return problems


async def validate_chart(chart: Path, parameters: list[schemas.ParameterDeclaration]) -> None:
    """Raises an InvalidRequestError that names all problems of the chart."""
    problems = []
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as platform_values:
        yaml.safe_dump({"global": {"kaapana": PLATFORM_VALUE_PLACEHOLDERS}}, platform_values)
        platform_values.flush()
        lint = await helm.lint(chart, Path(platform_values.name))
    if not lint.ok:
        problems.append(f"helm lint rejects the chart:\n{lint.message.replace(str(chart), 'chart')}")

    values_file = chart / "values.yaml"
    try:
        values = yaml.safe_load(values_file.read_text()) if values_file.is_file() else {}
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as error:
        problems.append(f"The values.yaml of the chart is not valid YAML: {error}")
    else:
        problems += _check_parameters(parameters, values)

    if problems:
        raise InvalidRequestError(
            "The extension brings a helm-chart content that cannot be registered. Its developer has to fix "
            "these problems:\n- " + "\n- ".join(problems)
        )
