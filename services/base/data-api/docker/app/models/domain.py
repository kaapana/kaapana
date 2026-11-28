from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

# Length of the metadata key columns.
METADATA_KEY_MAX_LENGTH = 255


class Artifact(BaseModel):
    """Binary or auxiliary file uploaded to the service (e.g. thumbnails).

    The actual bytes are stored by the service (e.g. on local
    disk or object storage) and are addressed by the `id`.
    """

    # The limits are the columns' sizes, and text columns cannot hold NUL; such a value would fail the insert,
    # which on upload comes after the bytes are saved.
    id: str = Field(..., max_length=255, description="Stable identifier of the artifact within a metadata entry")
    filename: Optional[str] = Field(
        None, max_length=512, pattern=r"^[^\x00]*$", description="Original or suggested filename"
    )
    content_type: Optional[str] = Field(
        None, max_length=255, pattern=r"^[^\x00]*$", description="MIME type of the artifact content"
    )
    size_bytes: Optional[int] = Field(None, ge=0, le=2**63 - 1, description="Size of the artifact in bytes, if known")


class MetadataEntry(BaseModel):
    """Schema-validated metadata attached to a data entity under a specific key."""

    key: str = Field(
        ..., max_length=METADATA_KEY_MAX_LENGTH, description="Metadata key (must have a registered JSON Schema)"
    )
    data: Dict[str, Any] = Field(..., description="Metadata payload validated against the key's JSON Schema")
    artifacts: List[Artifact] = Field(
        default_factory=list,
        description="Artifacts associated with this metadata entry",
    )


class EntityLink(BaseModel):
    """Directed, typed edge between two data entities, with optional properties."""

    id: UUID = Field(..., description="Stable UUID identifying this link")
    source_id: UUID = Field(..., description="UUID of the entity the link originates from")
    target_id: UUID = Field(..., description="UUID of the entity the link points to")
    link_type: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Free-form edge type; the string 'contains' is treated as a tree edge",
    )
    properties: Dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary JSON properties attached to this edge",
    )
    created_at: Optional[datetime] = Field(None, description="Timestamp when the link was created (UTC)")


class EntityLinkCreate(BaseModel):
    """Request body for creating a new outgoing link from a source entity."""

    target_id: UUID = Field(..., description="UUID of the target entity")
    link_type: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Edge type; 'contains' is cycle-checked server-side",
    )
    properties: Dict[str, Any] = Field(default_factory=dict, description="Optional JSON properties for the edge")


class DataEntity(BaseModel):
    """Top-level logical data entity identified by a UUID."""

    id: UUID = Field(
        default_factory=uuid4,
        description="Stable UUID that identifies this data entity; minted by the server when omitted on create",
    )
    # 512 characters keep a worst-case UTF-8 identifier under the GIN entry size limit (~2.7 kB);
    # Postgres text cannot hold NUL.
    alternative_identifiers: List[Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\x00]*$")]] = Field(
        default_factory=list,
        description="External identifiers to find this entity by (e.g. 'dicom-series:<uid>'); not unique",
    )
    created_at: Optional[datetime] = Field(
        None,
        description="Timestamp when the entity was first created (UTC)",
    )
    metadata: List[MetadataEntry] = Field(
        default_factory=list,
        description="Metadata entries attached to this data entity",
    )
