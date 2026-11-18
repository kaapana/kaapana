from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import UUID

from app.config import get_settings

# The longest file or folder name Linux file systems take.
_MAX_NAME_BYTES = 255


class UnsafeArtifactPath(Exception):
    """A metadata key or artifact id that cannot be a file or folder name of its own in the store."""


def check_artifact_name(value: str) -> str:
    """The store's file or folder name for ``value``; refuses one that would name another place, or none."""
    name = ArtifactStore._safe_component(value)
    if name in ("", ".", ".."):
        reason = "it is empty" if not name else "'.' and '..' name other folders"
    elif "\x00" in name:
        reason = "it contains NUL"
    # fsencode: a name listed from disk need not be UTF-8; it then holds surrogate escapes of its bytes.
    elif len(os.fsencode(name)) > _MAX_NAME_BYTES:
        reason = f"it is longer than {_MAX_NAME_BYTES} bytes in UTF-8"
    else:
        return name
    shown = value if len(value) <= 64 else value[:64] + "…"
    raise UnsafeArtifactPath(f"Metadata key or artifact id {shown!r} cannot name an artifact file: {reason}")


class ArtifactStore:
    """Simple artifact store that persists files under a local directory."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or Path(get_settings().ARTIFACTS_DIR)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._root = self.base_dir.resolve()

    @staticmethod
    def _safe_component(value: str) -> str:
        # Folders already on disk carry these names, so the mapping stays as it is.
        return value.replace("/", "_")

    def normalize_components(self, entity_id: str | UUID, metadata_key: str, artifact_id: str) -> tuple[str, str, str]:
        return (
            self._safe_component(str(entity_id)),
            self._safe_component(metadata_key),
            self._safe_component(artifact_id),
        )

    def _path_for(self, *names: str | UUID) -> Path:
        """``<base>/<entity id>[/<key>[/<file name>]]``; every store path is built here."""
        components = [check_artifact_name(str(name)) for name in names]
        path = self.base_dir.joinpath(*components)
        # Defence in depth: the names must lead to exactly this path below the store, through no link.
        if path.resolve() != self._root.joinpath(*components):
            raise UnsafeArtifactPath(f"Artifact path {'/'.join(components)!r} leads out of the artifact store")
        return path

    def save(
        self,
        entity_id: str | UUID,
        metadata_key: str,
        artifact_id: str,
        fileobj: BinaryIO,
    ) -> Path:
        path = self._path_for(entity_id, metadata_key, artifact_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as f:
            f.write(fileobj.read())
        return path

    def open(self, entity_id: str | UUID, metadata_key: str, artifact_id: str) -> BinaryIO:
        path = self._path_for(entity_id, metadata_key, artifact_id)
        return path.open("rb")

    def delete_artifact(self, entity_id: str | UUID, metadata_key: str, artifact_id: str) -> None:
        path = self._path_for(entity_id, metadata_key, artifact_id)
        path.unlink(missing_ok=True)
        self._cleanup_empty(path.parent)

    def delete_metadata_key(self, entity_id: str | UUID, metadata_key: str) -> None:
        key_dir = self._path_for(entity_id, metadata_key)
        shutil.rmtree(key_dir, ignore_errors=True)
        self._cleanup_empty(key_dir.parent)

    def delete_entity(self, entity_id: str | UUID) -> None:
        shutil.rmtree(self._path_for(entity_id), ignore_errors=True)

    def iter_artifact_files(self) -> Iterator[tuple[str, str, str, float]]:
        """(entity id, key, artifact file name, modification time) of every file in the store."""
        # Links are not followed: what they lead to is not the store's.
        if not self.base_dir.exists():
            return
        for entity_dir in self.base_dir.iterdir():
            if entity_dir.is_symlink() or not entity_dir.is_dir():
                continue
            for key_dir in entity_dir.iterdir():
                if key_dir.is_symlink() or not key_dir.is_dir():
                    continue
                for artifact_file in key_dir.iterdir():
                    try:
                        status = artifact_file.lstat()
                    except FileNotFoundError:
                        continue  # deleted meanwhile
                    if stat.S_ISREG(status.st_mode):
                        yield entity_dir.name, key_dir.name, artifact_file.name, status.st_mtime

    def _cleanup_empty(self, path: Path) -> None:
        current = path
        while current != self.base_dir and current.exists():
            if any(current.iterdir()):
                break
            current.rmdir()
            current = current.parent


_artifact_store: ArtifactStore | None = None


def get_artifact_store() -> ArtifactStore:
    global _artifact_store
    if _artifact_store is None:
        _artifact_store = ArtifactStore()
    return _artifact_store
