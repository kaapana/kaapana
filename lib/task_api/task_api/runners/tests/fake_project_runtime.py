import io
import json
from pathlib import Path
from typing import List

import httpx
from remote_compute_contract.archive import UnsafeArchive, iter_tar_chunks, safe_extract


class FakeProjectRuntime:
    """
    Stand-in for the project-runtime service of one project namespace, backed by the directory root
    that plays the project's workflow-data volume. The test only reaches that directory through it.
    """

    def __init__(self, root: Path):
        self.root = root
        self.requests: List[httpx.Request] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST" and request.url.path == "/filesystem/download":
            source = self.root / json.loads(request.read())["sub_path"]
            if not source.is_dir():
                return httpx.Response(404, json={"detail": "Directory does not exist"})
            return httpx.Response(200, content=b"".join(iter_tar_chunks(source)))
        if request.method == "PUT" and request.url.path == "/filesystem/upload":
            target = self.root / request.url.params["sub_path"]
            try:
                files = safe_extract(io.BytesIO(request.read()), target)
            except UnsafeArchive as error:
                return httpx.Response(400, json={"detail": str(error)})
            return httpx.Response(200, json={"files": len(files)})
        return httpx.Response(404, json={"detail": "not found"})
