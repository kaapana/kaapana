import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class ContentFiles(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str


class Content(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9-_]+$")
    contentType: str
    files: list[ContentFiles]


class Author(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    email: str | None = None


class RuntimeRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gpu: StrictBool | None = None
    memory: str | None = Field(default=None, pattern=r"^\d+(\.\d+)?(Ki|Mi|Gi|Ti|K|M|G|T)?$")
    cpu: float | None = Field(default=None, gt=0, strict=True)


class ExtensionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    name: str
    displayName: str = Field(min_length=1)
    description: str = Field(min_length=1)
    maturity: Literal["experimental", "stable"]
    documentation: str | None = Field(default=None, pattern=r"^https?://\S+$")
    runtimeRequirements: RuntimeRequirements | None = None
    authors: list[Author] | None = None
    license: str | None = None
    tags: list[str] | None = None
    version: str
    contents: list[Content]
    dependencies: list
