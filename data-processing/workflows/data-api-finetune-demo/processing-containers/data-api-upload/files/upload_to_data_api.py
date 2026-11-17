"""Store-agnostic write-back task — the mirror image of ``data-api-download``.

Reads the files produced by an upstream task on its input channel plus an
``upload_manifest.json`` control file, then:

1. uploads the files to the target store via the storage-api (``StorageClient``)
   — model files / arbitrary bytes go to S3; DICOM would STOW-RS to PACS — and
   gets back concrete storage coordinates;
2. creates a NEW Data API entity carrying those coordinates, the manifest's domain
   metadata (e.g. ``model``), the project's ``permissions`` and a ``provenance``
   entry from the trusted run-context env injected by the KaapanaTaskOperator
   (which workflow / run / task / image), plus the manifest's upstream entity IDs
   (lineage).

The entity carries the alternative identifier
``workflow-task:<dag id>/<run id>/<task id>`` and the bytes go under a key prefix
derived from it: a retry of the task stops if an earlier attempt already wrote the
entity, and otherwise writes the same object keys again. Files an earlier attempt
uploaded under the same names are overwritten; files under other names stay under
the prefix.

Provenance is operator-owned: it is built from env the platform injects, never
read from the manifest, so a producing task cannot forge "who made this". (This
is a discovery convention, not an enforced guarantee.) The
storage-api never touches the Data API; this task is the only place the two meet.
"""

import argparse
import asyncio
import json
import logging
import os
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple

import httpx
from data_api import DataClient, StorageClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("data-api-upload")

UPLOAD_MANIFEST_NAME = "upload_manifest.json"
PROVENANCE_KEY = "provenance"
PERMISSIONS_KEY = "permissions"
# The Data API's limit for one alternative identifier.
MAX_IDENTIFIER_LENGTH = 512

# The project bucket ("project-{short_id}") is shared with all other project data
# (incoming DICOM, workflow results, app I/O). Namespace every data-api write under
# this top-level prefix so it never collides with the rest of the bucket.
DATA_API_PREFIX = "data-api"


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


def _project_bucket() -> str:
    """Resolve the project's authoritative MinIO bucket from the Access Information
    Interface (AII), keyed by the operator-injected ``KAAPANA_PROJECT_IDENTIFIER``
    (the project UUID).

    AII (``Project.s3_bucket``) is the single source of truth — the bucket name is
    NOT derived locally, because the convention is not reconstructable for every
    project: the admin project's bucket is ``project-admin``, which cannot be
    derived from its UUID. AII is reachable from any task pod at ``KAAPANA_AII_URL``
    (injected by the KaapanaTaskOperator) and needs no auth for the read; the
    incoming-DICOM DAG resolves the bucket the same way. Callers may still override
    with ``UPLOAD_S3_BUCKET``.
    """
    identifier = os.environ.get("KAAPANA_PROJECT_IDENTIFIER", "").strip()
    if not identifier:
        return ""
    aii_url = os.environ.get("KAAPANA_AII_URL", "http://aii-service.services.svc:8080").rstrip("/")
    resp = httpx.get(f"{aii_url}/projects/{identifier}", timeout=30)
    resp.raise_for_status()
    bucket = resp.json().get("s3_bucket", "")
    if not bucket:
        raise RuntimeError(f"AII returned no s3_bucket for project {identifier!r}; set UPLOAD_S3_BUCKET to override")
    return bucket


def _s3_target(upload_id: str) -> dict:
    """Bucket + per-run key prefix for the model bytes.

    Bucket: explicit ``UPLOAD_S3_BUCKET`` override, else the project bucket inferred
    from ``KAAPANA_PROJECT_IDENTIFIER`` (see ``_project_bucket``). The project
    web-identity role's ``admin_project`` MinIO policy already grants PutObject on
    ``arn:aws:s3:::project-{short_id}/*``; the key is namespaced under
    ``DATA_API_PREFIX`` because the bucket is shared with other project data.
    """
    bucket = os.environ.get("UPLOAD_S3_BUCKET") or _project_bucket()
    if not bucket:
        raise RuntimeError("No S3 bucket: set UPLOAD_S3_BUCKET or KAAPANA_PROJECT_IDENTIFIER")
    return {
        "bucket": bucket,
        "key_prefix": f"{DATA_API_PREFIX}/{upload_id}/",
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
    upload_id = str(uuid.uuid5(uuid.NAMESPACE_URL, task_identifier))
    store = manifest.get("store", "s3")
    # "folder" (default): the artifact is the whole channel, stored under one prefix
    # and addressed by a single folder coordinate. "file": exactly one file, addressed
    # by a single object coordinate.
    unit = manifest.get("unit", "folder")
    if unit not in ("file", "folder"):
        raise RuntimeError(f"Manifest 'unit' must be 'file' or 'folder', got {unit!r}")
    if unit == "file" and len(files) != 1:
        raise RuntimeError(
            f"Manifest declares unit 'file' but {len(files)} files are on the input "
            f"channel {args.input}; use 'folder' for multi-file artifacts"
        )
    target = _s3_target(upload_id) if store == "s3" else manifest.get("target", {})
    if store == "s3":
        target = {**target, "unit": unit}

    written_by_this_task = {
        "type": "filter",
        "field": "alternative_identifiers",
        "op": "contains",
        "value": task_identifier,
    }
    # Trusted entries last: the manifest cannot supply its own provenance or project.
    metadata = {
        **manifest.get("metadata", {}),
        PROVENANCE_KEY: _build_provenance(manifest.get("upstream_entity_ids", [])),
        PERMISSIONS_KEY: {"project": os.environ["KAAPANA_PROJECT_IDENTIFIER"], "owner": None},
    }

    access_token = get_project_user_access_token()
    async with DataClient(access_token=access_token) as data, StorageClient(access_token=access_token) as storage:
        earlier = (await data.query(where=written_by_this_task, limit=1))["results"]
        if earlier:
            logger.info("An earlier attempt of %s already wrote entity %s", task_identifier, earlier[0]["id"])
            return

        # Bytes first: a later failure leaves objects a retry writes again under the
        # same keys, not a dangling coordinate. The returned coordinates are already in the Data
        # API's flat coordinate shape (type + store fields).
        logger.info(
            "Uploading bytes to store=%s (unit=%s) for %s",
            store,
            unit,
            task_identifier,
        )
        with ExitStack() as stack:
            handles = [(name, stack.enter_context(path.open("rb"))) for name, path in files]
            coordinates = await storage.upload(handles, store=store, target=target)

        result = await data.ensure_entity(
            where=written_by_this_task,
            entity={
                "alternative_identifiers": [task_identifier],
                "storage_coordinates": coordinates,
                "metadata": [{"key": key, "data": value, "artifacts": []} for key, value in metadata.items()],
            },
        )

    logger.info(
        "Wrote back entity %s (created=%s, %d file(s), store=%s, unit=%s) with metadata %s",
        result["entity"]["id"],
        result["created"],
        len(files),
        store,
        unit,
        list(metadata),
    )


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
