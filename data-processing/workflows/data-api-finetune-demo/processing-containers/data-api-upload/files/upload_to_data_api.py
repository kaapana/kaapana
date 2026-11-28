"""Store-agnostic write-back task — the mirror image of ``data-api-download``.

Reads the files produced by an upstream task on its input channel plus an
``upload_manifest.json`` control file, then:

1. ensures a NEW Data API entity with the alternative identifier
   ``workflow-task:<dag id>/<run id>/<task id>``, the run project's
   ``permissions`` and a ``provenance`` entry from the trusted run-context env
   injected by the KaapanaTaskOperator (which workflow / run / task / image,
   plus the manifest's upstream entity IDs as lineage); the storage-api renders
   the store's object keys from that entity;
2. uploads the files as the entity's bytes via the storage-api
   (``StorageClient``) into the manifest's ``store``, by default the registry's
   default upload store;
3. only then attaches the manifest's own metadata (e.g. ``model``), so the next
   run's model picker, which selects by it, never offers an entity without bytes.

A retry of the task finds the earlier attempt's entity by the identifier and
stops if the entity has a location and every manifest key is attached. Otherwise
it uploads again: the same entity renders the same object keys, so files an
earlier attempt uploaded under the same names are overwritten and files under
other names stay.

Provenance is operator-owned: it is built from env the platform injects, never
read from the manifest, so a producing task cannot forge "who made this". (This
is a discovery convention, not an enforced guarantee.)
"""

import argparse
import asyncio
import json
import logging
import os
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple

from data_api import DataClient, StorageClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("data-api-upload")

UPLOAD_MANIFEST_NAME = "upload_manifest.json"
PROVENANCE_KEY = "provenance"
PERMISSIONS_KEY = "permissions"
# The Data API's limit for one alternative identifier.
MAX_IDENTIFIER_LENGTH = 512


def _collect_files(channel: Path) -> List[Tuple[str, Path]]:
    """List every file under ``channel`` except the manifest control file."""
    files: List[Tuple[str, Path]] = []
    for path in sorted(channel.rglob("*")):
        if path.is_file() and path.name != UPLOAD_MANIFEST_NAME:
            files.append((path.relative_to(channel).as_posix(), path))
    return files


def _require_run_context() -> None:
    """Fail loud if the operator-injected run-context env is absent.

    The whole bootstrap loop hinges on a non-empty ``provenance.workflow_name``
    (the next run's model picker is scoped by it). If the KaapanaTaskOperator's
    env injection didn't reach the pod, an upload would otherwise succeed with
    empty provenance and the model would be SILENTLY unselectable next run — the
    worst failure to debug. The task id completes the entity's retry identity, the
    project its ``permissions``. These vars are always present in a real Task-API
    pod, so this guard only fires when something is genuinely broken.
    """
    required = ("KAAPANA_DAG_ID", "KAAPANA_WORKFLOW_RUN_ID", "KAAPANA_TASK_ID", "KAAPANA_PROJECT_IDENTIFIER")
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise RuntimeError(
            f"Missing run-context env {missing}; the KaapanaTaskOperator must inject "
            "it. Refusing to write a model without its provenance, retry identity "
            "and project."
        )


def _build_provenance(upstream_entity_ids: List[str]) -> dict:
    """Assemble provenance from trusted run-context env (operator-injected)."""
    return {
        "workflow_name": os.environ.get("KAAPANA_DAG_ID", ""),
        "workflow_run_id": os.environ.get("KAAPANA_WORKFLOW_RUN_ID", ""),
        "task_id": os.environ.get("KAAPANA_TASK_ID", ""),
        "image": os.environ.get("KAAPANA_IMAGE", ""),
        "produced_at": datetime.now(timezone.utc).isoformat(),
        "project": os.environ.get("KAAPANA_PROJECT_IDENTIFIER", ""),
        "upstream_entity_ids": upstream_entity_ids,
    }


async def _amain() -> None:
    from kaapanapy.helper import get_project_user_access_token

    parser = argparse.ArgumentParser()
    parser.add_argument("-i", "--input", type=Path, default=Path("/home/kaapana/results"))
    args = parser.parse_args()

    # Fail before writing any bytes if provenance would be empty.
    _require_run_context()

    manifest_path = args.input / UPLOAD_MANIFEST_NAME
    if not manifest_path.is_file():
        raise RuntimeError(f"No {UPLOAD_MANIFEST_NAME} on the input channel {args.input}")
    manifest = json.loads(manifest_path.read_text())

    files = _collect_files(args.input)
    if not files:
        raise RuntimeError(f"No files to upload on the input channel {args.input}")
    logger.info("Collected %d file(s) from input channel %s", len(files), args.input)

    task_identifier = (
        f"workflow-task:{os.environ['KAAPANA_DAG_ID']}/{os.environ['KAAPANA_WORKFLOW_RUN_ID']}"
        f"/{os.environ['KAAPANA_TASK_ID']}"
    )
    if len(task_identifier) > MAX_IDENTIFIER_LENGTH:
        raise RuntimeError(
            f"Task identifier {task_identifier!r} has {len(task_identifier)} characters; the Data API "
            f"stores at most {MAX_IDENTIFIER_LENGTH}. Refusing to upload bytes no entity could reference."
        )
    store = manifest.get("store")
    # "folder" (default): the artifact is the whole channel, stored and recorded as
    # one folder. "file": exactly one file, recorded as that object.
    unit = manifest.get("unit", "folder")
    if unit not in ("file", "folder"):
        raise RuntimeError(f"Manifest 'unit' must be 'file' or 'folder', got {unit!r}")
    if unit == "file" and len(files) != 1:
        raise RuntimeError(
            f"Manifest declares unit 'file' but {len(files)} files are on the input "
            f"channel {args.input}; use 'folder' for multi-file artifacts"
        )

    written_by_this_task = {
        "type": "filter",
        "field": "alternative_identifiers",
        "op": "contains",
        "value": task_identifier,
    }
    project = os.environ["KAAPANA_PROJECT_IDENTIFIER"]
    trusted = {
        PROVENANCE_KEY: _build_provenance(manifest.get("upstream_entity_ids", [])),
        PERMISSIONS_KEY: {"project": project, "owner": None},
    }
    # The manifest cannot supply its own provenance or project.
    metadata = {key: value for key, value in manifest.get("metadata", {}).items() if key not in trusted}

    async with (
        DataClient(access_token=get_project_user_access_token, project=project) as data,
        StorageClient(access_token=get_project_user_access_token, project=project) as storage,
    ):
        result = await data.ensure_entity(
            where=written_by_this_task,
            entity={
                "alternative_identifiers": [task_identifier],
                "metadata": [{"key": key, "data": value, "artifacts": []} for key, value in trusted.items()],
            },
        )
        entity_id = result["entity"]["id"]
        if not result["created"]:
            attached = {entry["key"] for entry in result["entity"]["metadata"]}
            # storage-api records a location only once every byte has landed.
            if attached >= set(metadata) and await storage.locations(entity_id):
                logger.info("An earlier attempt of %s already wrote entity %s", task_identifier, entity_id)
                return
            logger.info("Completing entity %s of an earlier attempt of %s", entity_id, task_identifier)

        logger.info("Uploading %d file(s) for entity %s (store=%s, unit=%s)", len(files), entity_id, store, unit)
        with ExitStack() as stack:
            handles = [(name, stack.enter_context(path.open("rb"))) for name, path in files]
            location = await storage.upload(entity_id, handles, store=store, unit=unit)

        for key, value in metadata.items():
            await data.attach_metadata(entity_id, key, value)

    logger.info(
        "Wrote back entity %s (created=%s, %d file(s) at %s) with metadata %s",
        entity_id,
        result["created"],
        len(files),
        location,
        list(metadata),
    )


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
