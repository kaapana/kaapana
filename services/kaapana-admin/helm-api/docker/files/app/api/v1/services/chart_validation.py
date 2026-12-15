import tempfile
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.api.v1.services.errors import InvalidChartError
from app.config import settings
from app.helm import Helm
from app.schemas import HelmChartContent
from app.utils.tar_files import InvalidTarFileError, unpack_tar_gz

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


def unpack_chart_file(chart_bytes: bytes, unpack_dir: Path) -> None:
    try:
        unpack_tar_gz(
            chart_bytes,
            unpack_dir,
            max_file_bytes=settings.MAX_CHART_FILE_BYTES,
            max_unpacked_bytes=settings.MAX_UNPACKED_CHART_BYTES,
            max_entries=settings.MAX_CHART_FILE_ENTRIES,
        )
    except InvalidTarFileError as error:
        raise InvalidChartError(str(error)) from None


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
