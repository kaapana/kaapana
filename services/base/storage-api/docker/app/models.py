from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

# DICOM UIDs are digits and dots; checked before a UID goes into a URL or an archive member name.
UID_PATTERN = r"^[0-9]+(\.[0-9]+)*$"
# As the DICOM routes take them from a caller: a UID of at most 64 characters (the DICOM maximum; stored locators
# keep UID_PATTERN), frame numbers, and the path of a bulk data element (hex tags and item indexes).
SOP_UID_PATTERN = r"^(?=.{1,64}$)[0-9]+(\.[0-9]+)*$"
FRAMES_PATTERN = r"^[1-9][0-9]{0,8}(,[1-9][0-9]{0,8})*$"
BULKDATA_PATH_PATTERN = r"^[0-9A-Fa-f]+(/[0-9A-Fa-f]+)*$"


class S3Locator(BaseModel):
    """One object, or with ``is_prefix`` every object under the folder ``key``, in an S3 store's bucket."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=1024, pattern=r"^[^\x00]*$")
    is_prefix: bool = False

    @model_validator(mode="after")
    def _folder_key(self) -> "S3Locator":
        # One spelling per folder, so that recording it twice is idempotent.
        if self.is_prefix and not self.key.endswith("/"):
            self.key += "/"
        return self


class PacsLocator(BaseModel):
    """One DICOM series in a PACS store."""

    model_config = ConfigDict(extra="forbid")

    study_uid: str = Field(..., pattern=UID_PATTERN)
    series_uid: str = Field(..., pattern=UID_PATTERN)


class Location(BaseModel):
    """Where bytes of an entity lie: a store of the registry and a locator of that store's type."""

    store: str
    locator: Dict[str, Any]


class RecordedLocation(Location):
    """A location as listed: its id, when it was recorded, and its store's type and download precedence, both null
    for a store no longer in the registry."""

    id: UUID
    type: Optional[str]
    download_precedence: Optional[int]
    created_at: datetime


class LocationFile(BaseModel):
    """A file of a location: its path within the location, its size, null where the store cannot tell it without
    reading the file, and whether its path is one the file endpoint and the archives serve."""

    path: str
    size: Optional[int]
    readable: bool


class UploadDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store: Optional[str] = Field(None, description="Store id; defaults to the registry's default_upload_store")
    unit: Literal["file", "folder"] = Field(
        "folder",
        description="'folder': record one location for everything under the rendered prefix; "
        "'file': store exactly one file and record its object.",
    )
    immutable: bool = Field(False, description="Mark the objects immutable; refused by a store with immutability never")


class DownloadRequest(BaseModel):
    entity_ids: List[UUID]
    format: Literal["tar", "zip"] = "tar"
