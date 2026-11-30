from __future__ import annotations

from collections.abc import Iterable
from enum import Enum
from typing import Any, Dict

from pydantic import BaseModel, Field


class EventResource(str, Enum):
    DATA_ENTITY = "data_entity"
    METADATA_KEY = "metadata_key"
    LINK = "link"


class EventAction(str, Enum):
    CREATED = "created"
    UPDATED = "updated"
    DELETED = "deleted"


class EventMessage(BaseModel):
    """A metadata key event reaches every subscriber; any other reaches unscoped admins and the readers of one of
    its ``projects``. Subscribers get it without ``projects``."""

    resource: EventResource = Field(..., description="Domain object that changed")
    action: EventAction = Field(..., description="Lifecycle event action")
    data: Dict[str, Any] = Field(default_factory=dict, description="Event payload for the resource")
    # Text, compared as the access checks compare it; a legacy entity has none.
    projects: list[str] = Field(default_factory=list, description="Projects whose readers get the event")

    @classmethod
    def build(
        cls, resource: EventResource, action: EventAction, projects: Iterable[Any] = (), **data: Any
    ) -> "EventMessage":
        """``projects`` may repeat one or hold None, a legacy entity's."""
        return cls(
            resource=resource, action=action, projects=sorted({str(p) for p in projects if p is not None}), data=data
        )
