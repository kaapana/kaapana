import copy
import io
import json
import tarfile
from pathlib import Path

from app import examples

CHART = Path(__file__).parent / "examples/jupyterlab/helm-chart-content/chart"


def archive(content=examples.HELM_CHART_CONTENT, chart=CHART, entries=(), mtime=0) -> bytes:
    """Pack a helm-chart content as the Extension Manager sends it, with extra tar entries at the end."""

    def stamped(info):
        info.mtime = mtime
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        if content is not None:
            data = content if isinstance(content, bytes) else json.dumps(content).encode()
            info = tarfile.TarInfo("helm-chart-content.json")
            info.size = len(data)
            tar.addfile(stamped(info), io.BytesIO(data))
        if chart is not None:
            tar.add(chart, arcname="chart", filter=stamped)
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def registration(version="4.3.0", name="jupyterlab", chart=CHART, **content) -> bytes:
    """Pack the example content with the given name, version and changed fields."""
    body = copy.deepcopy(examples.HELM_CHART_CONTENT)
    body.update(name=name, version=version, **content)
    return archive(body, chart)


async def put(client, body, path="/v1/applications/jupyterlab/versions/4.3.0", content_type="application/gzip"):
    return await client.put(path, content=body, headers={"Content-Type": content_type})


async def register(client, version="4.3.0", name="jupyterlab", chart=CHART, **content):
    path = f"/v1/applications/{name}/versions/{version}"
    return await put(client, registration(version, name, chart, **content), path)
