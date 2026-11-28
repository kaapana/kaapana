"""The store registry: the stores storage-api brokers, read once from the YAML file at ``STORE_REGISTRY_FILE``,
mounted from a Secret as it holds the stores' credentials::

    default_upload_store: minio
    stores:
      - id: minio
        type: s3
        endpoint_url: http://minio-service.services.svc:9000
        region: us-east-1
        bucket: kaapana-data
        access_key: "..."
        secret_key: "..."
        connect_timeout: 10                      # seconds
        read_timeout: 60                         # seconds
        max_attempts: 4                          # per request, the first included
        layout: "{project_id}/{entity_id}/{path}"   # without a layout the store is read-only
        immutability: optional                   # optional | always | never
        projects: "*"                            # or a list of project ids; governs uploads only
        download_precedence: 10                  # default 0; of an entity's stores, only the highest serve a download
      - id: dcm4chee
        type: pacs
        dicomweb_url: http://dcm4chee-service.services.svc:8080/dcm4chee-arc/aets/KAAPANA/rs
        uploads: true                            # false (default): read-only; an upload is one DICOM series
        projects: "*"                            # as for an S3 store
        download_precedence: 0                   # as for an S3 store

A layout renders the object key of an uploaded file from ``entity_id``, ``project_id``, ``project_short_id``,
``metadata.<key>.<field>`` and, as its last component, the file's relative ``path``. Every layout contains
``{entity_id}``, so each entity's files lie under a prefix of their own.
"""

from __future__ import annotations

import re
from typing import Annotated, ClassVar, List, Literal, Mapping, Optional, Tuple, Union
from uuid import UUID

import yaml
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, model_validator

_VARIABLE = re.compile(r"\{([^{}]*)\}")
_ENTITY_VARIABLES = {"entity_id", "project_id", "project_short_id"}


def layout_variables(layout: str) -> List[str]:
    return _VARIABLE.findall(layout)


def _check_layout(layout: str) -> None:
    variables = layout_variables(layout)
    if not layout.endswith("/{path}") or variables.count("path") != 1:
        raise ValueError("layout must end in a component '/{path}' and use {path} nowhere else")
    literal = _VARIABLE.sub("", layout)
    if "{" in literal or "}" in literal:
        raise ValueError("layout has an unmatched brace")
    for name in variables:
        parts = name.split(".")
        if name not in _ENTITY_VARIABLES | {"path"} and not (len(parts) == 3 and parts[0] == "metadata" and all(parts)):
            raise ValueError(
                f"layout variable {{{name}}} is not one of {sorted(_ENTITY_VARIABLES)}, metadata.<key>.<field> or path"
            )
    if any(part in ("", ".", "..") for part in layout.split("/")):
        raise ValueError("layout has an empty, '.' or '..' component")
    # A shared prefix would let one entity's folder location cover another entity's files, and another entity's
    # upload overwrite them or, with the same bytes, count an immutable one as its own.
    if "entity_id" not in variables:
        raise ValueError("layout must contain {entity_id}")


def check_folder_name(name: str, value: object) -> str:
    """``value`` if it is a single folder name, else ValueError."""
    if not isinstance(value, str) or value in ("", ".", "..") or any(c in value for c in "/\\\x00"):
        raise ValueError(f"Layout variable {{{name}}} = {value!r} is not a single folder name")
    return value


def render_prefix(layout: str, values: Mapping[str, str]) -> str:
    """The layout up to ``{path}`` with each variable replaced by its value in ``values``."""
    return _VARIABLE.sub(lambda match: values[match.group(1)], layout.removesuffix("{path}"))


class _BaseStore(BaseModel):
    """What both store types have: the projects whose entities' uploads the store takes, and its rank among the
    stores of an entity on download."""

    projects: Union[Literal["*"], List[UUID]] = "*"
    download_precedence: int = 0

    def serves(self, project: Optional[str]) -> bool:
        if self.projects == "*":
            return True
        try:
            return project is not None and UUID(project) in self.projects
        except ValueError:
            return False


class S3Store(_BaseStore):
    # Without it, str() of a validation error quotes the input, credentials included; exc.errors() still holds
    # the input, so only the message may be logged or answered.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    upload_units: ClassVar[Tuple[str, ...]] = ("file", "folder")

    id: str = Field(min_length=1)
    type: Literal["s3"]
    endpoint_url: AnyHttpUrl
    region: str = "us-east-1"
    bucket: str = Field(pattern=r"^[a-zA-Z0-9.\-_]{1,255}$")  # botocore's plain bucket name; an ARN is refused
    access_key: SecretStr
    secret_key: SecretStr
    # Per request, attempts include the first. A frozen store costs attempts x read timeout per request.
    connect_timeout: float = Field(10, gt=0)
    read_timeout: float = Field(60, gt=0)
    max_attempts: int = Field(4, ge=1)
    layout: Optional[str] = None
    immutability: Literal["optional", "always", "never"] = "optional"

    @model_validator(mode="after")
    def _valid_layout(self) -> "S3Store":
        if self.layout is not None:
            _check_layout(self.layout)
        return self

    @property
    def accepts_uploads(self) -> bool:
        return self.layout is not None


class PacsStore(_BaseStore):
    model_config = ConfigDict(extra="forbid")
    # What an S3 store sets in fields is fixed here: one upload is one series, which the PACS files by its UIDs,
    # and the PACS itself decides whether a stored instance is replaced.
    upload_units: ClassVar[Tuple[str, ...]] = ("folder",)
    layout: ClassVar[None] = None
    immutability: ClassVar[str] = "never"

    id: str = Field(min_length=1)
    type: Literal["pacs"]
    dicomweb_url: AnyHttpUrl
    uploads: bool = False

    @property
    def accepts_uploads(self) -> bool:
        return self.uploads


Store = Annotated[Union[S3Store, PacsStore], Field(discriminator="type")]


class StoreRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)  # as for S3Store

    default_upload_store: str
    stores: List[Store]

    @model_validator(mode="after")
    def _consistent(self) -> "StoreRegistry":
        ids = [store.id for store in self.stores]
        if duplicates := sorted({store_id for store_id in ids if ids.count(store_id) > 1}):
            raise ValueError(f"duplicate store ids {duplicates}")
        default = next((store for store in self.stores if store.id == self.default_upload_store), None)
        if default is None or not default.accepts_uploads:
            raise ValueError(f"default_upload_store {self.default_upload_store!r} is not a store that accepts uploads")
        return self


def load_registry(path: str) -> StoreRegistry:
    with open(path, encoding="utf-8") as file:
        return StoreRegistry.model_validate(yaml.safe_load(file))
