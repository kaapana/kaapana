from __future__ import annotations

import time
from dataclasses import dataclass

from app.db.models import ArtifactORM, DataEntityORM, MetadataEntryORM
from app.services.artifact_store import ArtifactStore, UnsafeArtifactPath
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# An upload writes its file before it commits its record, so a file younger than this may belong to
# an artifact committed after the records below were read; it is left for a later prune.
# Assumes the store's clock is within the window of the server's; a file dated in the future is never pruned.
PRUNE_GRACE_SECONDS = 3600


@dataclass
class ArtifactPruneStats:
    scanned_files: int
    deleted_files: int

    @property
    def skipped_files(self) -> int:
        return max(self.scanned_files - self.deleted_files, 0)


async def prune_orphan_artifacts(db: AsyncSession, store: ArtifactStore) -> ArtifactPruneStats:
    stmt = (
        select(DataEntityORM.id, MetadataEntryORM.key, ArtifactORM.artifact_id)
        .join(MetadataEntryORM, MetadataEntryORM.entity_id == DataEntityORM.id)
        .join(ArtifactORM, ArtifactORM.metadata_entry_id == MetadataEntryORM.id)
    )
    result = await db.execute(stmt)
    valid = {
        store.normalize_components(str(entity_id), key, artifact_id) for entity_id, key, artifact_id in result.all()
    }

    written_before = time.time() - PRUNE_GRACE_SECONDS
    scanned = deleted = 0
    for safe_entity, safe_key, safe_artifact, modified in store.iter_artifact_files():
        scanned += 1
        if (safe_entity, safe_key, safe_artifact) in valid or modified > written_before:
            continue
        try:
            store.delete_artifact(safe_entity, safe_key, safe_artifact)
        except UnsafeArtifactPath:
            continue  # listed through a link that leads out of the store: not the store's file
        deleted += 1

    return ArtifactPruneStats(scanned_files=scanned, deleted_files=deleted)
