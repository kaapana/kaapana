from __future__ import annotations

from urllib.parse import quote
from uuid import UUID

from app.auth import Access, get_access, require_entity_access
from app.db.models import ArtifactORM, MetadataEntryORM
from app.db.session import get_async_db
from app.models.domain import Artifact, DataEntity
from app.models.events import EventAction
from app.services.artifact_store import artifact_file_name, check_artifact_name, get_artifact_store
from app.services.entity_repository import artifact_to_orm
from data_api_auth import Right
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .helpers import (
    artifact_files,
    broadcast_entity_event,
    delete_artifact_files,
    flush_metadata_write,
    get_metadata_schema,
    lock_entity,
    require_entity,
    require_entity_response,
)

router = APIRouter(tags=["artifacts"])


@router.post(
    "/entities/{entity_id}/metadata/{key}/artifacts/{artifact_id}",
    response_model=DataEntity,
    summary="Upload an artifact for a metadata entry",
)
async def upload_artifact(
    entity_id: UUID,
    key: str,
    artifact_id: str,
    file: UploadFile = File(...),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
) -> DataEntity:
    # Before anything is written: a refused upload must not have replaced the stored file.
    try:
        artifact = Artifact(id=artifact_id, filename=file.filename, content_type=file.content_type)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc
    await lock_entity(db, entity_id)
    project = await require_entity_access(db, access, entity_id, Right.METADATA_WRITE)
    entity = await require_entity(db, entity_id)
    before = artifact_files(entity)

    metadata_entry = next((m for m in entity.metadata_entries if m.key == key), None)
    if metadata_entry is None:
        await get_metadata_schema(db, key)
        metadata_entry = MetadataEntryORM(key=key, data={})
        entity.metadata_entries.append(metadata_entry)

    existing_artifact = next((a for a in metadata_entry.artifacts if a.artifact_id == artifact_id), None)
    if existing_artifact is not None:
        metadata_entry.artifacts.remove(existing_artifact)

    # Refused as attach refuses it, although the file is no longer named after it.
    check_artifact_name(artifact_id)
    store = get_artifact_store()
    stored = artifact_to_orm(artifact)
    path = store.save(str(entity_id), key, stored.stored_name, file.file)
    try:
        stored.size_bytes = path.stat().st_size
        metadata_entry.artifacts.append(stored)
        replaced = before - artifact_files(entity)
        await flush_metadata_write(db, entity_id, key)
    except BaseException:
        # Nothing was committed, so nothing points at the new file.
        store.delete_artifact(str(entity_id), key, stored.stored_name)
        raise
    # A commit that fails may still have happened, so the new file stays; prune takes it if nothing points at it.
    await db.commit()
    delete_artifact_files(replaced)
    updated = await require_entity_response(db, entity_id)
    await broadcast_entity_event(EventAction.UPDATED, updated, project)
    return updated


@router.get(
    "/entities/{entity_id}/metadata/{key}/artifacts/{artifact_id}",
    summary="Download an artifact for a metadata entry",
)
async def download_artifact(
    entity_id: UUID,
    key: str,
    artifact_id: str,
    disposition: str = Query("attachment", regex="^(inline|attachment)$"),
    access: Access = Depends(get_access),
    db: AsyncSession = Depends(get_async_db),
):
    await require_entity_access(db, access, entity_id)
    entity = await require_entity(db, entity_id)

    metadata_entry = next((m for m in entity.metadata_entries if m.key == key), None)
    if metadata_entry is None:
        raise HTTPException(status_code=404, detail="Metadata entry not found")

    artifact = next((a for a in metadata_entry.artifacts if a.artifact_id == artifact_id), None)
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    store = get_artifact_store()
    fileobj = None
    for _ in range(3):
        try:
            fileobj = store.open(str(entity_id), key, artifact_file_name(artifact.artifact_id, artifact.stored_name))
            break
        except FileNotFoundError:
            # A re-upload deletes the file it replaces right after its commit; the record then names the new file.
            tried = artifact.stored_name
            artifact = await db.scalar(
                select(ArtifactORM)
                .join(MetadataEntryORM)
                .where(
                    MetadataEntryORM.entity_id == entity_id,
                    MetadataEntryORM.key == key,
                    ArtifactORM.artifact_id == artifact_id,
                )
                .execution_options(populate_existing=True)
            )
            if artifact is None or artifact.stored_name == tried:
                break
    if fileobj is None:
        # Listed without ever being uploaded, or its file is gone.
        raise HTTPException(status_code=404, detail="Artifact file is missing")

    dispo = "inline" if disposition == "inline" else "attachment"
    filename = artifact.filename or artifact.artifact_id
    # As Starlette's FileResponse builds it: a plain name quoted, any other percent-encoded (RFC 6266),
    # so no name can break the header or fail its latin-1 encoding.
    encoded = quote(filename, safe="")
    content_disposition = (
        f'{dispo}; filename="{filename}"' if encoded == filename else f"{dispo}; filename*=utf-8''{encoded}"
    )
    # The uploader picks the content type, so an HTML or SVG artifact would otherwise run scripts on the platform
    # origin with the viewer's session; a CSP sandbox adds to any iframe sandbox, so it holds in data-ui too.
    headers = {"Content-Disposition": content_disposition, "X-Content-Type-Options": "nosniff"}
    if dispo == "inline":
        headers["Content-Security-Policy"] = "sandbox"

    return StreamingResponse(
        fileobj,
        media_type=artifact.content_type or "application/octet-stream",
        headers=headers,
    )
