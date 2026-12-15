import gzip
import io
import tarfile
import tempfile
import zlib
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.api.v1.services.errors import InvalidChartError
from app.config import settings
from app.helm import Helm
from app.schemas import HelmChartContent

CONTENT_FILE_NAME = "helm-chart-content.json"
CHART_FOLDER_NAME = "chart"
VALUES_FILE_NAME = "values.yaml"


async def validate_chart_file(chart_bytes: bytes, helm: Helm) -> HelmChartContent:
    with tempfile.TemporaryDirectory() as temp_dir:
        unpack_dir = Path(temp_dir)
        chart_dir = unpack_dir / CHART_FOLDER_NAME

        unpack_chart_file(chart_bytes, unpack_dir)
        _check_root_entries(unpack_dir)
        chart_content = _read_content_file(unpack_dir / CONTENT_FILE_NAME)
        _check_parameters(chart_content, chart_dir)
        await _lint(helm, chart_dir)

    return chart_content


def unpack_chart_file(chart_bytes: bytes, target_dir: Path) -> None:
    tar_bytes = _decompress(chart_bytes)
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            _check_members(tar.getmembers())
            tar.extractall(target_dir, filter="data")
    except tarfile.FilterError as error:
        raise InvalidChartError(f"The file holds the path '{error.tarinfo.name}', which leads out of it.") from None
    except tarfile.TarError as error:
        raise InvalidChartError(f"The file is not a readable tar.gz file: {error}") from None


def _decompress(chart_bytes: bytes) -> bytes:
    max_file_bytes = settings.MAX_CHART_FILE_BYTES
    max_unpacked_bytes = settings.MAX_UNPACKED_CHART_BYTES

    if len(chart_bytes) > max_file_bytes:
        raise InvalidChartError(f"The file is larger than {_as_mib(max_file_bytes)}.")

    try:
        with gzip.GzipFile(fileobj=io.BytesIO(chart_bytes)) as gzip_file:
            tar_bytes = gzip_file.read(max_unpacked_bytes + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise InvalidChartError(f"The file is not a readable tar.gz file: {error}") from None

    if len(tar_bytes) > max_unpacked_bytes:
        raise InvalidChartError(f"The file unpacks to more than {_as_mib(max_unpacked_bytes)}.")
    return tar_bytes


def _check_members(members: list[tarfile.TarInfo]) -> None:
    max_entries = settings.MAX_CHART_FILE_ENTRIES
    if len(members) > max_entries:
        raise InvalidChartError(f"The file holds more than {max_entries} entries.")

    for member in members:
        if member.issym() or member.islnk():
            raise InvalidChartError(f"The file holds the link '{member.name}', and links are not allowed.")
        if member.issparse() or not (member.isfile() or member.isdir()):
            raise InvalidChartError(f"The file holds '{member.name}', which is neither a file nor a folder.")


def _check_root_entries(unpack_dir: Path) -> None:
    if not (unpack_dir / CONTENT_FILE_NAME).is_file():
        raise InvalidChartError(f"The file holds no '{CONTENT_FILE_NAME}' at its root.")
    if not (unpack_dir / CHART_FOLDER_NAME).is_dir():
        raise InvalidChartError(f"The file holds no folder '{CHART_FOLDER_NAME}' at its root.")

    allowed_names = {CONTENT_FILE_NAME, CHART_FOLDER_NAME}
    other_names = sorted(entry.name for entry in unpack_dir.iterdir() if entry.name not in allowed_names)
    if other_names:
        raise InvalidChartError(
            f"Only '{CONTENT_FILE_NAME}' and '{CHART_FOLDER_NAME}' are allowed at the root of the file, "
            f"but it also holds: {', '.join(other_names)}."
        )


def _read_content_file(content_file: Path) -> HelmChartContent:
    try:
        return HelmChartContent.model_validate_json(content_file.read_bytes())
    except ValidationError as error:
        problems = [_describe_field_error(field_error) for field_error in error.errors()]
        raise InvalidChartError(f"'{CONTENT_FILE_NAME}' is not valid:\n- " + "\n- ".join(problems)) from None


def _describe_field_error(field_error: dict) -> str:
    field = ".".join(str(part) for part in field_error["loc"])
    if not field:
        return field_error["msg"]
    return f"{field}: {field_error['msg']}"


def _check_parameters(chart_content: HelmChartContent, chart_dir: Path) -> None:
    chart_values = _read_values_file(chart_dir / VALUES_FILE_NAME)
    unknown = [
        parameter for parameter in chart_content.parameters if not _has_value(chart_values, parameter.chart_value)
    ]
    if unknown:
        raise InvalidChartError(
            "\n".join(
                f"The parameter '{parameter.key}' sets the chart value '{parameter.chart_value}', "
                f"which does not exist in the {VALUES_FILE_NAME} of the chart."
                for parameter in unknown
            )
        )


def _read_values_file(values_file: Path) -> object:
    if not values_file.is_file():
        return {}
    try:
        return yaml.safe_load(values_file.read_text())
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as error:
        raise InvalidChartError(f"The {VALUES_FILE_NAME} of the chart is not valid YAML: {error}") from None


def _has_value(chart_values: object, dotted_path: str) -> bool:
    current = chart_values
    for key in dotted_path.split("."):
        if not isinstance(current, dict) or key not in current:
            return False
        current = current[key]
    return True


async def _lint(helm: Helm, chart_dir: Path) -> None:
    result = await helm.lint(chart_dir)
    if not result.ok:
        message = result.message.replace(str(chart_dir), CHART_FOLDER_NAME)
        raise InvalidChartError(f"helm lint rejects the chart:\n{message}")


def _as_mib(size_in_bytes: int) -> str:
    return f"{size_in_bytes / 2**20:g} MiB"
