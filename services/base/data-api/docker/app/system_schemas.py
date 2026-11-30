"""Platform-shipped ("system") metadata schemas.

These are the schemas the Data API registers on every install through alembic
data-migrations (an existing registration of the key is kept), so they exist before
any producer runs; a producer may still register one itself (ingest registers
``permissions`` when it is missing). Each migration keeps a frozen copy; a test fails
when this module drifts from the migration that last shipped the key.

``provenance`` records the execution context that produced an entity — which
workflow / run / task / image, when, in which project, and the upstream entity
IDs it derived from. A tool can then *discover* entities by producer (e.g. the
fine-tune demo scoping selectable models to those its own workflow produced).

``model`` describes a trained/fine-tunable AI model entity. Unlike
``provenance`` its producer is a workflow (the fine-tune demo) rather than the
platform; it is shipped here purely for baseline availability so the demo works
on a fresh install (a metadata POST whose key has no registered schema is
rejected) and any tool can discover model entities by it. A workflow needing a
key the platform does not ship registers it itself at run time via a DAG
operator (see the demo's ``ensure-data-schema`` task), not here.
``dataset`` marks an entity as a named dataset whose members are attached via
contains links.
``permissions`` records the project an entity belongs to, which decides who may
read and write it (see ``app.auth``).
"""

from __future__ import annotations

PROVENANCE_SCHEMA_KEY = "provenance"

PROVENANCE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Provenance",
    "description": (
        "Execution context that produced this entity (workflow/run/task/image, "
        "project, time) plus the upstream entity IDs it derived from."
    ),
    "properties": {
        "workflow_name": {
            "type": "string",
            "description": "Producing workflow identifier (Airflow dag_id).",
        },
        "workflow_run_id": {
            "type": "string",
            "description": "Producing workflow run identifier (Airflow run_id).",
        },
        "task_id": {"type": "string", "description": "Producing task identifier."},
        "image": {"type": "string", "description": "Producing operator image."},
        "produced_at": {
            "type": "string",
            "format": "date-time",
            "description": "ISO-8601 timestamp the entity was produced.",
        },
        "project": {"type": "string", "description": "Owning project identifier."},
        "upstream_entity_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Entity IDs this entity was derived from (lineage).",
        },
    },
    # Permissive: producers may record extra context without a schema bump.
    "additionalProperties": True,
}

MODEL_SCHEMA_KEY = "model"

MODEL_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Model",
    "description": "Describes a trained/fine-tunable AI model entity (permissive in v1).",
    "properties": {
        "name": {"type": "string", "title": "Model name"},
        "framework": {"type": "string", "title": "Framework"},
        "trained_from_scratch": {"type": "boolean", "title": "From scratch"},
    },
    "additionalProperties": True,
}

DATASET_SCHEMA_KEY = "dataset"

DATASET_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Dataset",
    "description": "Marks an entity as a dataset; members are attached via 'contains' links.",
    "properties": {
        "name": {
            "type": "string",
            "title": "Dataset name",
            "description": "Human-readable name of the dataset.",
        },
    },
    "required": ["name"],
    "additionalProperties": True,
}

PERMISSIONS_SCHEMA_KEY = "permissions"

PERMISSIONS_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "title": "Permissions",
    "description": "Permissions and project associations for the entity",
    "properties": {
        "project": {
            "type": "string",
            "description": "Project ID that owns this entity",
        },
        "owner": {
            "type": ["string", "null"],
            "description": "Owner of the entity, null by default",
        },
    },
    "additionalProperties": True,
}

SYSTEM_SCHEMAS = {
    PROVENANCE_SCHEMA_KEY: PROVENANCE_SCHEMA,
    MODEL_SCHEMA_KEY: MODEL_SCHEMA,
    DATASET_SCHEMA_KEY: DATASET_SCHEMA,
    PERMISSIONS_SCHEMA_KEY: PERMISSIONS_SCHEMA,
}
