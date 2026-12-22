from dataclasses import dataclass
from uuid import UUID

import httpx

TIMEOUT_S = 5.0


class AiiError(Exception):
    pass


@dataclass(frozen=True)
class AiiProject:
    namespace: str
    is_archived: bool


class Aii:
    """The access information interface knows the projects and their Kubernetes namespaces."""

    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._url = url
        self._transport = transport

    async def get_project(self, project_id: UUID) -> AiiProject | None:
        """Read the Kubernetes namespace of a project and whether it is archived.

        The result is None when AII does not know the project. It raises AiiError when AII cannot be read.
        """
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
            namespace = project.get("kubernetes_namespace")
            is_archived = project.get("is_archived")
        except (ValueError, AttributeError):
            raise AiiError("AII does not answer with a project.") from None
        if not isinstance(namespace, str) or not namespace:
            raise AiiError("AII returns no Kubernetes namespace for the project.")
        if not isinstance(is_archived, bool):
            raise AiiError("AII does not tell whether the project is archived.")
        return AiiProject(namespace=namespace, is_archived=is_archived)
