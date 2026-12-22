import io
import tarfile
from pathlib import Path

EXAMPLE_DIR = Path(__file__).parent / "examples/jupyterlab/helm-chart-content"
CHART = EXAMPLE_DIR / "chart"
CHART_FILES = ["Chart.yaml", "templates", "templates/configmap.yaml", "values.yaml"]
# If this value were passed with --set, helm would split it at the comma and at the equals sign.
TRICKY_VALUE = "/a, b = c"


def pack_folder(folder=EXAMPLE_DIR):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for entry in sorted(folder.iterdir()):
            tar.add(entry, arcname=entry.name)
    return buffer.getvalue()


async def register(client, chart_bytes, chart_id="jupyterlab"):
    return await client.post(
        "/v1/charts",
        data={"chart_id": chart_id},
        files={"chart_file": ("chart.tar.gz", chart_bytes, "application/gzip")},
    )
