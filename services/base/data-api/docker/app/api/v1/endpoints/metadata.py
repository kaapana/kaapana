from __future__ import annotations

import json
from typing import Annotated, Any, Dict, Iterable, Literal, Sequence
from uuid import UUID

from app.auth import Access, get_access, in_scope, permissions_project, require_entity_access
from app.db.models import MetadataEntryORM, MetadataSchemaORM
from app.db.session import get_async_db
from app.models.domain import METADATA_KEY_MAX_LENGTH, DataEntity, MetadataEntry
from app.models.events import EventAction
from app.services.entity_repository import metadata_entry_to_orm
from app.system_schemas import PERMISSIONS_SCHEMA_KEY
from data_api_auth import Right
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from jsonschema import Draft7Validator, SchemaError
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .helpers import (
    StrictJSONRoute,
    artifact_files,
    broadcast_entity_event,
    broadcast_metadata_key_event,
    commit_and_return_entity,
    commit_metadata_write,
    delete_artifact_files,
    get_metadata_schema_optional,
    lock_entity,
    require_entity,
    validate_metadata_entries,
)

router = APIRouter(tags=["metadata"], route_class=StrictJSONRoute)


class MetadataFieldInfo(BaseModel):
    key: str
    path: str
    field: str
    value_type: str | None = Field(None, description="Primitive JSON type inferred from schema or data")
    source: Literal["schema", "data", "schema+data"]
    description: str | None = None
    occurrences: int | None = Field(None, description="Number of sampled metadata entries containing this field")
    example: Any | None = None


class MetadataFieldListResponse(BaseModel):
    key: str
    total_entries: int
    sampled_entries: int
    fields: list[MetadataFieldInfo]


class MetadataFieldValuesResponse(BaseModel):
    key: str
    path: str
    field: str
    value_type: str | None = None
    values: list[Any]
    sampled_entries: int
    matches: int


def _validate_schema_document(schema: dict) -> None:
    try:
        Draft7Validator.check_schema(schema)
    except SchemaError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON Schema: {exc.message}") from exc


@router.post("/metadata/keys/{key}", summary="Register or replace a metadata schema by key")
async def register_metadata_schema(
    key: Annotated[str, Path(max_length=METADATA_KEY_MAX_LENGTH)],
    schema: dict,
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> dict:
    """Schemas are global. Metadata write in any project registers a new key; only admins replace one."""
    # Clients collapse them as URL path segments, and as folder names they would leave the entity's artifacts.
    if key in (".", ".."):
        raise HTTPException(
            status_code=400, detail=f"Metadata key {key!r} is not allowed: '.' and '..' name other paths"
        )
    _validate_schema_document(schema)
    if access.scope(Right.METADATA_WRITE) == frozenset():
        raise HTTPException(status_code=403, detail="Registering a metadata schema needs metadata write in a project")
    # One statement, so concurrent first registrations of a key cannot collide on its unique index;
    # xmax is 0 only on a row this statement inserted, not on one it updated.
    stmt = insert(MetadataSchemaORM).values(key=key, schema=schema)
    if access.caller.is_admin:
        stmt = stmt.on_conflict_do_update(
            index_elements=[MetadataSchemaORM.key], set_={"schema": stmt.excluded["schema"]}
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=[MetadataSchemaORM.key])
    is_new = (await db.execute(stmt.returning(literal_column("xmax = 0")))).scalar_one_or_none()
    if is_new is None:
        raise HTTPException(status_code=403, detail=f"Metadata schema '{key}' exists; only admins may replace it")
    await db.commit()
    await broadcast_metadata_key_event(EventAction.CREATED if is_new else EventAction.UPDATED, key, schema)
    return {"key": key, "schema": schema}


@router.get("/metadata/keys", summary="List all registered metadata keys")
async def list_metadata_keys(db: AsyncSession = Depends(get_async_db)) -> list[str]:
    result = await db.execute(select(MetadataSchemaORM.key))
    keys = result.scalars().all()
    keys.sort()
    return keys


@router.get("/metadata/keys/{key}", summary="Fetch a metadata schema by key")
async def get_metadata_schema_endpoint(key: str, db: AsyncSession = Depends(get_async_db)) -> dict:
    schema = await get_metadata_schema_optional(db, key)
    if schema is None:
        raise HTTPException(status_code=404, detail="Metadata schema not found")
    return {"key": schema.key, "schema": schema.schema}


@router.delete("/metadata/keys/{key}", status_code=204, summary="Remove a metadata schema by key")
async def delete_metadata_schema(
    key: str, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> Response:
    access.require_admin("delete a metadata schema")
    stmt = select(MetadataSchemaORM).where(MetadataSchemaORM.key == key)
    result = await db.execute(stmt)
    schema = result.scalar_one_or_none()
    if schema is None:
        raise HTTPException(status_code=404, detail="Metadata schema not found")

    # Check if any entities are using this metadata key
    usage_count = await db.scalar(select(func.count()).where(MetadataEntryORM.key == key))
    if usage_count and usage_count > 0:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete metadata schema '{key}': it is used by {usage_count} entity/entities",
        )

    await db.delete(schema)
    await db.commit()
    await broadcast_metadata_key_event(EventAction.DELETED, key)
    return Response(status_code=204)


@router.get(
    "/metadata/keys/{key}/fields",
    response_model=MetadataFieldListResponse,
    summary="List metadata fields observed for a key",
)
async def describe_metadata_fields(
    key: str,
    sample_size: int = Query(1000, ge=10, le=5000, description="Maximum metadata entries to sample"),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> MetadataFieldListResponse:
    entries = _readable_entries(key, access)
    total_entries = await db.scalar(select(func.count()).where(entries)) or 0
    stmt = select(MetadataEntryORM.data).where(entries).limit(sample_size)
    result = await db.execute(stmt)
    payloads = result.scalars().all()
    sampled_entries = len(payloads)

    data_stats = _collect_data_field_stats(payloads)
    schema_record = await get_metadata_schema_optional(db, key)
    schema_fields = _collect_schema_fields(schema_record.schema) if schema_record else {}
    fields = _combine_field_descriptions(key, schema_fields, data_stats)

    return MetadataFieldListResponse(
        key=key,
        total_entries=int(total_entries),
        sampled_entries=sampled_entries,
        fields=fields,
    )


@router.get(
    "/metadata/keys/{key}/field-values",
    response_model=MetadataFieldValuesResponse,
    summary="Sample unique values for a metadata field",
)
async def sample_metadata_field_values(
    key: str,
    path: str = Query(..., description="Dot-delimited path inside the metadata entry"),
    limit: int = Query(25, ge=1, le=100),
    sample_size: int = Query(1000, ge=10, le=5000, description="Maximum metadata entries to analyze"),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> MetadataFieldValuesResponse:
    normalized_path = path.strip()
    stmt = select(MetadataEntryORM.data).where(_readable_entries(key, access)).limit(sample_size)
    result = await db.execute(stmt)
    payloads = result.scalars().all()

    seen_tokens: set[str] = set()
    values: list[Any] = []
    matches = 0
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        value = _resolve_metadata_path(payload, normalized_path)
        if value is None:
            continue
        matches += 1
        if len(values) >= limit:
            continue
        token = _freeze_value(value)
        if token in seen_tokens:
            continue
        seen_tokens.add(token)
        values.append(value)

    schema_record = await get_metadata_schema_optional(db, key)
    schema_fields = _collect_schema_fields(schema_record.schema) if schema_record else {}
    schema_info = schema_fields.get(normalized_path)
    value_type = schema_info.get("value_type") if schema_info else None
    if value_type is None and values:
        inferred = {_infer_value_type(v) for v in values}
        if len(inferred) == 1:
            value_type = next(iter(inferred))
        elif inferred:
            value_type = "mixed"

    return MetadataFieldValuesResponse(
        key=key,
        path=normalized_path,
        field=_field_full_path(key, normalized_path),
        value_type=value_type,
        values=values,
        sampled_entries=len(payloads),
        matches=matches,
    )


@router.post(
    "/entities/{entity_id}/metadata",
    response_model=DataEntity,
    summary="Attach metadata to an entity (schema must be registered first)",
)
async def attach_metadata(
    entity_id: UUID,
    entry: MetadataEntry,
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> DataEntity:
    """A new ``permissions`` project moves the entity: the destination needs metadata write by the token
    alone, as the Project header names the source. The entity keeps its owner unless an admin names one."""
    destination = permissions_project(entry) if entry.key == PERMISSIONS_SCHEMA_KEY else None
    await validate_metadata_entries(db, [entry])
    await lock_entity(db, entity_id)
    project = await require_entity_access(db, access, entity_id, Right.METADATA_WRITE)
    if destination is not None and str(destination) != project:
        access.require(Right.METADATA_WRITE, destination, narrowed=False)
    entity = await require_entity(db, entity_id)
    before = artifact_files(entity)
    existing_entry = next((m for m in entity.metadata_entries if m.key == entry.key), None)
    admin_names_owner = access.caller.is_admin and "owner" in entry.data
    if destination is not None and existing_entry is not None and not admin_names_owner:
        # The owner is attribution, so moving an entity must not make the mover its owner.
        entry.data["owner"] = existing_entry.data.get("owner")
    new_entry = metadata_entry_to_orm(entry)
    if existing_entry is not None:
        # An edit re-sends the artifacts it keeps (data-ui does): they keep their files.
        stored_names = {a.artifact_id: a.stored_name for a in existing_entry.artifacts}
        for artifact in new_entry.artifacts:
            if artifact.artifact_id in stored_names:
                artifact.stored_name = stored_names[artifact.artifact_id]
        entity.metadata_entries.remove(existing_entry)
        # A flush inserts before it deletes; the new row would collide on (entity_id, key).
        await db.flush()

    entity.metadata_entries.append(new_entry)
    dropped = before - artifact_files(entity)
    updated = await commit_metadata_write(db, entity_id, entry.key)
    delete_artifact_files(dropped)
    await broadcast_entity_event(EventAction.UPDATED, updated, project, destination)
    return updated


@router.delete(
    "/entities/{entity_id}/metadata/{key}",
    response_model=DataEntity,
    summary="Delete a metadata entry for an entity",
)
async def delete_metadata_entry(
    entity_id: UUID, key: str, access: Access = Depends(get_access), db: AsyncSession = Depends(get_async_db)
) -> DataEntity:
    if key == PERMISSIONS_SCHEMA_KEY:
        raise HTTPException(
            status_code=400, detail="The permissions entry cannot be deleted; attach one with another project to move"
        )
    await lock_entity(db, entity_id)
    project = await require_entity_access(db, access, entity_id, Right.METADATA_WRITE)
    entity = await require_entity(db, entity_id)
    metadata_entry = next((m for m in entity.metadata_entries if m.key == key), None)
    if metadata_entry is None:
        raise HTTPException(status_code=404, detail="Metadata entry not found")

    before = artifact_files(entity)
    entity.metadata_entries.remove(metadata_entry)
    dropped = before - artifact_files(entity)
    updated = await commit_and_return_entity(db, entity_id)
    delete_artifact_files(dropped)
    await broadcast_entity_event(EventAction.UPDATED, updated, project)
    return updated


# ---------------------------------------------------------------------------
# Internal helpers for metadata field statistics
# ---------------------------------------------------------------------------


def _readable_entries(key: str, access: Access):
    scope = access.scope(Right.METADATA_READ)
    if scope is None:
        return MetadataEntryORM.key == key
    return and_(MetadataEntryORM.key == key, in_scope(MetadataEntryORM.entity_id, scope))


def _collect_schema_fields(schema: dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    fields: Dict[str, Dict[str, Any]] = {}

    def _walk(node: dict[str, Any], path: tuple[str, ...]) -> None:
        raw_type = node.get("type")
        schema_type: str | None
        if isinstance(raw_type, list):
            schema_type = next((t for t in raw_type if t != "null"), raw_type[0] if raw_type else None)
        else:
            schema_type = raw_type

        description = node.get("description")
        if schema_type == "object":
            properties = node.get("properties") or {}
            if isinstance(properties, dict):
                for child_key, child_schema in properties.items():
                    if isinstance(child_schema, dict):
                        _walk(child_schema, path + (str(child_key),))
            return

        if schema_type in {"array"} and path:
            fields[".".join(path)] = {
                "value_type": "array",
                "description": description,
            }
            return

        if path and schema_type is not None:
            fields[".".join(path)] = {
                "value_type": schema_type,
                "description": description,
            }

    _walk(schema, tuple())
    return fields


def _collect_data_field_stats(
    payloads: Sequence[dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    stats: Dict[str, Dict[str, Any]] = {}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        for path, value in _flatten_metadata_values(payload):
            info = stats.setdefault(path, {"count": 0, "types": set(), "example": None})
            info["count"] += 1
            info["types"].add(_infer_value_type(value))
            if info["example"] is None:
                info["example"] = value
    return stats


def _flatten_metadata_values(payload: Any, prefix: Sequence[str] | None = None) -> Iterable[tuple[str, Any]]:
    prefix = tuple(prefix or ())
    if isinstance(payload, dict):
        for key, value in payload.items():
            yield from _flatten_metadata_values(value, prefix + (str(key),))
        return

    path = ".".join(prefix)
    if path:
        yield path, payload


def _field_full_path(key: str, path: str) -> str:
    return f"metadata.{key}" + (f".{path}" if path else "")


def _combine_field_descriptions(
    key: str,
    schema_fields: Dict[str, Dict[str, Any]],
    data_stats: Dict[str, Dict[str, Any]],
) -> list[MetadataFieldInfo]:
    paths = set(schema_fields.keys()) | set(data_stats.keys())
    results: list[MetadataFieldInfo] = []
    for path in sorted(paths):
        schema_info = schema_fields.get(path)
        data_info = data_stats.get(path)
        if schema_info and data_info:
            source: Literal["schema", "data", "schema+data"] = "schema+data"
        elif schema_info:
            source = "schema"
        else:
            source = "data"

        value_type = schema_info.get("value_type") if schema_info else None
        if value_type is None and data_info:
            types = data_info.get("types") or set()
            if len(types) == 1:
                value_type = next(iter(types))
            elif types:
                value_type = "mixed"

        occurrences = data_info.get("count") if data_info else None
        example = data_info.get("example") if data_info else None
        description = schema_info.get("description") if schema_info else None
        results.append(
            MetadataFieldInfo(
                key=key,
                path=path,
                field=_field_full_path(key, path),
                value_type=value_type,
                source=source,
                description=description,
                occurrences=occurrences,
                example=example,
            ),
        )
    return results


def _resolve_metadata_path(payload: dict[str, Any], path: str) -> Any:
    if not path:
        return payload
    value: Any = payload
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def _freeze_value(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def _infer_value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__
