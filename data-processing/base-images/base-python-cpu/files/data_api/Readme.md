# data_api — async client SDK for the Kaapana Data API & Storage API

`data_api` is the **single programmatic gate** to the Kaapana Data API for Python
callers (operators, processing containers, backend services). It ships two async
clients built on `httpx.AsyncClient`:

- **`DataClient`** — entities & metadata: query / aggregate (group entities by a
  metadata value, one page of groups) / index / get-entity /
  resolve-dataset-members / list metadata keys / get a key's schema, plus writes
  (create or ensure entity, register metadata schema, attach metadata, link,
  upload artifact).
- **`StorageClient`** — the bytes of entities, addressed by entity id:
  store-agnostic bulk download (stream the storage-api tar archive and unpack it
  as `<entity_id>/<files>`, with a completeness check), upload, and registering
  or listing an entity's locations.

## Configuration (environment)

Both clients derive in-cluster defaults from the environment (no kaapanapy
dependency); pass `base_url` explicitly to override.

| Variable | Used for | Default |
|---|---|---|
| `KAAPANA_DATA_API_URL` | Data API base URL | `http://data-api.<ns>.svc/v1` |
| `KAAPANA_STORAGE_API_URL` | Storage API base URL | `http://storage-api.<ns>.svc` |
| `KAAPANA_SERVICES_NAMESPACE` / `SERVICES_NAMESPACE` | `<ns>` above | `services` |

`access_token` is a token or a callable returning one (both services answer
401 without one); it is sent as
`Authorization: Bearer` and `x-forwarded-access-token`. A callable is asked
before every request, retries included, so a long run is not stuck with an
expired token; it is called synchronously and should cache, as kaapanapy's
`get_project_user_access_token` does. `project` (a project UUID) narrows every
request to that project via the `Project` header (`{"id": "<uuid>"}`); without
it a request covers every project the token grants. `retries` (default 6) is how
often a request is resent after a transport error or a 429/5xx answer, with
backoff; a 503 that carries `Retry-After` is returned to the caller instead.
Streamed uploads and downloads follow rules of their own (see the docstrings).

## Usage

```python
import asyncio
from data_api import DataClient, StorageClient
from kaapanapy.helper import get_project_user_access_token


async def main(get_token, project_id):
    async with (
        DataClient(access_token=get_token, project=project_id) as data,
        StorageClient(access_token=get_token, project=project_id) as storage,
    ):
        # select entities that carry a model, then materialise them on disk
        ids = await data.query_index(
            where={
                "type": "filter",
                "op": "has_key",
                "field": "metadata.model",
            }
        )
        await storage.download_entities(ids, "/home/kaapana/downloads")


asyncio.run(main(get_project_user_access_token, project_id))
```

Writing entities (e.g. an ingestion operator). storage-api needs the entity
before its bytes: it renders the store layout from the entity's project.

```python
async with (
    DataClient(access_token=get_project_user_access_token) as data,
    StorageClient(access_token=get_project_user_access_token) as storage,
):
    await data.register_metadata_schema("dicom-series", schema)
    entity = await data.create_entity({"metadata": [{"key": "permissions", "data": {"project": pid, "owner": None}}]})
    eid = entity["id"]
    # bytes that already lie in a store (admin) ...
    await storage.register_location(eid, "dcm4chee", {"study_uid": study_uid, "series_uid": series_uid})
    # ... or new bytes, written under the default store's layout
    await storage.upload(eid, [("model.pt", open("model.pt", "rb"))], unit="folder")
    await data.attach_metadata(eid, "dicom-series", tags)
    await data.upload_artifact(eid, "dicom-series", "thumbnail", png_bytes, content_type="image/png")
```

Sync callers (Airflow PythonOperator tasks, CLIs) wrap the async entry point with
`asyncio.run(...)`.

## `data_api_auth` — token verification and project scope for the services

A separate top-level package in the same distribution, used by data-api and
storage-api to authenticate and authorize requests; it never imports `data_api`.
`data_api_auth` maps verified Keycloak claims to a `Caller` and decides project
scope (`Project` header, AII rights `kaapana.ai/metadata` and
`kaapana.ai/data`); `data_api_auth.verify` checks the token itself and needs
the `auth` extra (`pip install "data-api[auth]"`).

```python
from data_api_auth import Right, caller_from_claims, extract_token, parse_project_header, require
from data_api_auth.verify import TokenVerifier

verifier = TokenVerifier.from_openid_configuration(
    "https://<host>/auth/realms/kaapana/.well-known/openid-configuration",
    audience="kaapana",
    ca_file="/etc/certs/kaapana.pem",
)
token = extract_token(headers.get("Authorization"), headers.get("x-forwarded-access-token"))
caller = caller_from_claims(verifier.verify(token))  # InvalidToken / ValueError -> 401
require(caller, Right.METADATA_WRITE, project_id, parse_project_header(headers.get("Project")))  # Forbidden -> 403
```

## Tests

```bash
pip install -e ".[test,auth]"
pytest data_api data_api_auth
```
