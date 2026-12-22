from dataclasses import dataclass
from uuid import UUID

import httpx

TIMEOUT_S = 5.0


class AiiError(Exception):
    pass


@dataclass(frozen=True)
class AiiProject:
    name: str
    short_id: str
    namespace: str
    bucket: str
    is_archived: bool


class Aii:
    """The access information interface knows the projects and their Kubernetes namespaces."""

    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._url = url
        self._transport = transport

    async def get_project(self, project_id: UUID) -> AiiProject | None:
        """The result is None when AII does not know the project. It raises AiiError when AII cannot be read."""
        url = f"{self._url}/projects/{project_id}"
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.get(url)
        except httpx.HTTPError as error:
            raise AiiError(f"AII cannot be reached: {error!r}") from None

        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        if response.status_code != httpx.codes.OK:
            raise AiiError(f"AII answers {response.status_code} to the request for the project.")

        try:
            project = response.json()
            fields = {
                "name": project.get("name"),
                "short_id": project.get("short_id"),
                "namespace": project.get("kubernetes_namespace"),
                "bucket": project.get("s3_bucket"),
            }
            is_archived = project.get("is_archived")
        except (ValueError, AttributeError):
            raise AiiError("AII does not answer with a project.") from None
        missing = [name for name, value in fields.items() if not isinstance(value, str) or not value]
        if missing:
            raise AiiError(f"AII returns a project without: {', '.join(missing)}.")
        if not isinstance(is_archived, bool):
            raise AiiError("AII does not tell whether the project is archived.")
        return AiiProject(**fields, is_archived=is_archived)
