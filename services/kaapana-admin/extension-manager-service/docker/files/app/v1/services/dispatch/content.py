import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
from pydantic import BaseModel

from .exceptions import ConsumerError

EXTENSION_ID_LABEL = "kaapana.immutable.extension.id"
CONTENT_NAME_LABEL = "kaapana.immutable.extension.content_name"
EXTENSION_NAME_LABEL = "kaapana.extension.name"
EXTENSION_VERSION_LABEL = "kaapana.extension.version"


@dataclass
class InstallationResult:
    success: bool
    message: str | None = None
    location: str | None = None


class Content(BaseModel):
    name: str
    content_type: str
    path: Optional[Path] = None
    location: Optional[str] = None
    extension_id: Optional[uuid.UUID] = None
    extension_name: Optional[str] = None
    extension_version: Optional[str] = None


class InstalledContent(BaseModel):
    location: str
    extension_version: Optional[str] = None


def extension_labels(content: Content) -> list[dict[str, str | None]]:
    """The labels that link an entry of a consumer to the extension that installed it."""
    return [
        {"key": EXTENSION_ID_LABEL, "value": str(content.extension_id)},
        {"key": CONTENT_NAME_LABEL, "value": content.name},
        {"key": EXTENSION_NAME_LABEL, "value": content.extension_name},
        {"key": EXTENSION_VERSION_LABEL, "value": content.extension_version},
    ]


class ContentInstaller(ABC):
    """The interface to a consumer.

    Every consumer lists its entries at `{api_url}{collection}`, filters them with `?label=<key>=<value>`, and accepts
    an id that the Extension Manager chooses. The location of an entry is `{collection}/{id}`.
    """

    api_url: str
    collection: str

    def new_location(self) -> str:
        return f"{self.collection}/{uuid.uuid4()}"

    async def find_installed(self, content: Content) -> list[InstalledContent]:
        """List the entries that the consumer has for this content of this extension, in any version."""
        params = {"label": [f"{EXTENSION_ID_LABEL}={content.extension_id}", f"{CONTENT_NAME_LABEL}={content.name}"]}
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{self.api_url}{self.collection}", params=params)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise ConsumerError(
                f"Failed to look up content '{content.name}', API responded with "
                f"status code {response.status_code}: {response.text}"
            ) from e
        return [self._to_installed_content(entry) for entry in response.json()]

    def _to_installed_content(self, entry: dict) -> InstalledContent:
        labels = {label["key"]: label["value"] for label in entry["labels"]}
        return InstalledContent(
            location=f"{self.collection}/{entry['id']}", extension_version=labels.get(EXTENSION_VERSION_LABEL)
        )

    @abstractmethod
    def can_install(self, content: Content) -> bool:
        pass

    @abstractmethod
    async def install(self, content: Content) -> InstallationResult:
        pass

    @abstractmethod
    async def update(self, content: Content) -> InstallationResult:
        pass

    @abstractmethod
    async def uninstall(self, content: Content) -> None:
        pass

    def validate(self, content: Content) -> None:
        pass
