from pathlib import Path

from app.config import settings
from app.utils.tar_files import unpack_tar_gz

CONTENT_FILE_NAME = "helm-chart-content.json"
CHART_FOLDER_NAME = "chart"


def unpack_chart_file(chart_bytes: bytes, unpack_dir: Path) -> None:
    """Unpack a chart file within the limits of the settings. Raises InvalidTarFileError when it cannot be unpacked."""
    unpack_tar_gz(
        chart_bytes,
        unpack_dir,
        max_file_bytes=settings.MAX_CHART_FILE_BYTES,
        max_unpacked_bytes=settings.MAX_UNPACKED_CHART_BYTES,
        max_entries=settings.MAX_CHART_FILE_ENTRIES,
    )
