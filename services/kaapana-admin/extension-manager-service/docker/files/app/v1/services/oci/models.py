import uuid

from pydantic import BaseModel, Field


class ContentFiles(BaseModel):
    path: str


class Content(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9-_]+$")
    contentType: str
    files: list[ContentFiles]


class ExtensionManifest(BaseModel):
    id: uuid.UUID
    name: str
    version: str
    contents: list[Content]
    dependencies: list
