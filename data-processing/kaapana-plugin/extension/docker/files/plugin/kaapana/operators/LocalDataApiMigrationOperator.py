import asyncio
import math
import traceback
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import PurePosixPath

import httpx
from data_api import DataClient, StorageClient
from kaapanapy.helper import get_opensearch_client, get_project_user_access_token
from kaapanapy.helper.HelperMinioSessionManager import HelperMinioSessionManager
from kaapanapy.helper.HelperOpensearch import DicomTags
from kaapanapy.settings import ServicesSettings

from kaapana.operators.HelperThumbnails import NO_THUMBNAIL_MODALITIES
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator
from kaapana.operators.LocalDataApiDicomwebEntryOperator import (
    ENTRY_KEY,
    SERIES_ATTRIBUTES,
    STUDY_ATTRIBUTES,
    _attach,
    _failure,
    build_entry,
    ensure_schema,
    entry_attributes,
    entry_schema,
    representative,
)
from kaapana.operators.LocalDataApiUploadOperator import DICOM_UID, _projects_by_short_id

ADMIN_PROJECT = "admin"
PACS_STORE = "dcm4chee"
SERIES_KEY = "dicom-series"
VALIDATION_KEY = "dicom-series-validation"
# LocalJson2MetaOperator renamed the first on its way into OpenSearch.
BODYPART_KEY, OPENSEARCH_BODYPART_KEY = "predicted_bodypart_string", "00000000 PredictedBodypart_keyword"
VALIDATION_TAG = "00111001 ValidationResults_object"
ERRORS, WARNINGS, VALIDATED_AT = (
    "00111002 ValidationErrors_integer",
    "00111003 ValidationWarnings_integer",
    "00111004 ValidationDate_datetime",
)

# Low, so that ingest keeps its share of data-api, the PACS, OpenSearch and MinIO.
CONCURRENCY = 4

# dicom-web-filter answers a project's whole mapping at once.
READ_TIMEOUT_SECONDS = 120

# What the clients raise once their retries could not reach a service; every further series would wait as long.
UNREACHABLE = (httpx.ConnectError, httpx.ConnectTimeout)

# The most series the report names per list.
LISTED = 100

COUNTS = (
    "entities created",
    "series complete, nothing written",
    "series written to",
    "series left for a later run",
    "series not processed, a service is unreachable",
)


class LocalDataApiMigrationOperator(KaapanaPythonBaseOperator):
    """
    Gives each series that dicom-web-filter maps to a project what ingest (``LocalDataApiUploadOperator`` and
    ``LocalDataApiDicomwebEntryOperator``) gives a series it receives, read from the old stores and without a DICOM
    file. The DAG's docstring says how the params steer a run.

    For each project of ``target_projects`` the series' entity gets, of what it lacks:

    1. the entity itself, ``dicom-series:<SeriesInstanceUID>`` with ``permissions`` of the project;
    2. its location in the PACS;
    3. the ``dicomweb`` entry, built by ingest's functions from dicom-web-filter's instance listing and the header of
       the representative instance;
    4. the ``dicom-series`` entry: the series' document in the project's OpenSearch index;
    5. the thumbnail: ``thumbnails/<SeriesInstanceUID>.png`` in the project's bucket;
    6. the ``dicom-series-validation`` entry: the validation result OpenSearch kept, and the newest HTML report under
       ``staticwebsiteresults/batch/<SeriesInstanceUID>/`` in the project's bucket as its artifact.

    The viewers need only 1 to 3, so they come first: what the old stores lack cannot keep a series out of the
    viewers. What they lack leaves the series incomplete, and the report names it.

    A series the PACS holds no instance of gets nothing, whatever entities it has: dicom-web-filter keeps mapping a
    series the PACS no longer has, and an entity of it would point at nothing. The report names such a series.
    """

    def start(self, ds, **kwargs):
        asyncio.run(self._migrate(_projects_by_short_id(), kwargs["dag_run"], kwargs["params"]))

    async def _migrate(self, projects: dict, dag_run, params: dict):
        run_identifier = f"workflow-task:{dag_run.dag_id}/{dag_run.run_id}/{self.task_id}"
        unknown = set(params["projects"]) - projects.keys()
        assert not unknown, f"Unknown projects {sorted(unknown)}"
        scope = set(params["projects"]) or projects.keys()
        levels = entry_attributes(STUDY_ATTRIBUTES, SERIES_ATTRIBUTES)
        minio = HelperMinioSessionManager()

        counts = Counter()
        studies, mapped, targets = {}, {}, {}
        written, failed, incomplete, absent = set(), {}, [], []
        budget, held, unreachable = math.inf if params["limit"] is None else params["limit"], 0, False
        semaphore, slots = asyncio.Semaphore(CONCURRENCY), asyncio.Condition()

        async def migrate(series_uid: str) -> list | None:
            """Writes what the series' entities lack; what the old stores lack, None if the PACS holds no instance of
            the series."""
            study_uid = studies[series_uid]
            for uid in (study_uid, series_uid):
                assert DICOM_UID.fullmatch(uid), f"{uid!r} is not a DICOM UID"
            url = f"{ServicesSettings().dicom_web_filter_url}/studies/{study_uid}/series/{series_uid}"
            # Asked before anything is written, so that a series the PACS no longer holds gets nothing.
            instances = await _dicom_json(http, f"{url}/instances")
            if not instances:
                return None
            lacking, entry = [], None
            for short_id in targets[series_uid]:
                project = projects[short_id]
                # 1. the entity
                identifier = f"dicom-series:{series_uid}"
                permissions = {"project": project["id"], "owner": None}
                result = await data_api.ensure_entity(
                    where=_series_in_project(identifier, project["id"]),
                    entity={
                        "alternative_identifiers": [identifier, run_identifier],
                        "metadata": [{"key": "permissions", "data": permissions, "artifacts": []}],
                    },
                )
                entity_id, entries = result["entity"]["id"], _entries(result["entity"])
                counts["entities created"] += result["created"]
                if result["created"]:
                    written.add(series_uid)
                # 2. the PACS location
                locator = {"study_uid": study_uid, "series_uid": series_uid}
                if result["created"] or not any(
                    location["store"] == PACS_STORE and location["locator"] == locator
                    for location in await storage_api.locations(entity_id)
                ):
                    await storage_api.register_location(entity_id, PACS_STORE, locator)
                    written.add(series_uid)
                # 3. the dicomweb entry, the same in each project
                if ENTRY_KEY not in entries:
                    entry = entry or await dicomweb_entry(http, url, instances, levels)
                    await _attach(data_api, entity_id, entry)
                    written.add(series_uid)
                # 4. the dicom-series entry
                document = None
                if SERIES_KEY not in entries or VALIDATION_KEY not in entries:
                    document = await _document(project["opensearch_index"], series_uid)
                if document is not None and SERIES_KEY not in entries:
                    entries = _entries(await data_api.attach_metadata(entity_id, SERIES_KEY, series_data(document)))
                    written.add(series_uid)
                elif SERIES_KEY not in entries:
                    lacking.append(f"{short_id}: {SERIES_KEY}, no OpenSearch document")
                # 5. the thumbnail
                series = entries.get(SERIES_KEY)
                if (
                    series is not None
                    and not _has_thumbnail(series)
                    and _modality(series) not in NO_THUMBNAIL_MODALITIES
                ):
                    name = f"thumbnails/{series_uid}.png"
                    if name in await _objects(minio, project["s3_bucket"], name):
                        png = await asyncio.to_thread(_read, minio, project["s3_bucket"], name)
                        await data_api.upload_artifact(
                            entity_id,
                            SERIES_KEY,
                            "thumbnail",
                            png,
                            filename=f"{series_uid}.png",
                            content_type="image/png",
                        )
                        written.add(series_uid)
                    else:
                        lacking.append(f"{short_id}: thumbnail, none in MinIO")
                # 6. the validation result
                validation = entries.get(VALIDATION_KEY)
                if validation is None or _missing_reports(validation):
                    reports = await _objects(minio, project["s3_bucket"], f"staticwebsiteresults/batch/{series_uid}/")
                if validation is None:
                    found = (document or {}).get(VALIDATION_TAG)
                    if not found and short_id != ADMIN_PROJECT:
                        # Without an HTML report, only the admin project's document got the validator's result.
                        admin_document = await _document(projects[ADMIN_PROJECT]["opensearch_index"], series_uid)
                        found = (admin_document or {}).get(VALIDATION_TAG)
                    report = max((name for name in reports if name.endswith(".html")), key=reports.get, default=None)
                    data = validation_entry(found, report and PurePosixPath(report).name)
                    if data is None:
                        lacking.append(f"{short_id}: {VALIDATION_KEY}, no validation result in OpenSearch or MinIO")
                    else:
                        entity = await data_api.attach_metadata(entity_id, VALIDATION_KEY, data)
                        validation = _entries(entity)[VALIDATION_KEY]
                        written.add(series_uid)
                # Also a report whose upload failed after its entry was attached, in an earlier run.
                for name in _missing_reports(validation):
                    path = next((path for path in reports if PurePosixPath(path).name == name), None)
                    if path is None:
                        lacking.append(f"{short_id}: {VALIDATION_KEY} report {name}, none in MinIO")
                        continue
                    html = await asyncio.to_thread(_read, minio, project["s3_bucket"], path)
                    await data_api.upload_artifact(
                        entity_id,
                        VALIDATION_KEY,
                        f"report-{PurePosixPath(name).stem}",
                        html,
                        filename=name,
                        content_type="text/html",
                    )
                    written.add(series_uid)
            return lacking

        async def attempt(series_uid: str) -> None:
            nonlocal budget, held, unreachable
            async with semaphore:
                async with slots:
                    # A slot held by a series in flight comes back unless it writes: only a series no slot can come
                    # back for is left for a later run, so that a run writes to as many series as the limit allows.
                    await slots.wait_for(lambda: budget > 0 or held == 0)
                    if unreachable:
                        counts["series not processed, a service is unreachable"] += 1
                        return
                    if budget == 0:
                        counts["series left for a later run"] += 1
                        return
                    # Reserved before the series is looked at, so that concurrent series cannot overrun the limit.
                    budget, held = budget - 1, held + 1
                try:
                    lacking = await migrate(series_uid)
                except Exception as e:
                    traceback.print_exc()
                    failed[series_uid] = _failure(series_uid, e)
                    unreachable |= isinstance(e, UNREACHABLE)
                else:
                    if lacking is None:
                        absent.append(series_uid)
                    else:
                        incomplete.extend(f"{series_uid} in {reason}" for reason in lacking)
                        counts["series complete, nothing written"] += not lacking and series_uid not in written
                async with slots:
                    held -= 1
                    # Given back by a series written nothing to, so that one failing on every run cannot use up the
                    # limit.
                    if series_uid in written:
                        counts["series written to"] += 1
                    else:
                        budget += 1
                    slots.notify_all()

        try:
            async with (
                DataClient(access_token=get_project_user_access_token) as data_api,
                StorageClient(access_token=get_project_user_access_token) as storage_api,
                httpx.AsyncClient(timeout=READ_TIMEOUT_SECONDS) as http,
            ):
                missing = {SERIES_KEY, VALIDATION_KEY} - set(await data_api.list_metadata_keys())
                # Their schemas are literals inside the ingest upload, which registers them with its first series.
                assert not missing, f"No schema registered for {sorted(missing)}: ingest one series first"
                await ensure_schema(data_api, entry_schema(*levels))
                studies, mapped = await _mapping(http, projects)
                for series_uid, short_ids in mapped.items():
                    if in_scope := [short_id for short_id in target_projects(short_ids) if short_id in scope]:
                        targets[series_uid] = in_scope
                await asyncio.gather(*(attempt(series_uid) for series_uid in sorted(targets)))
        finally:
            print(f"Projects: {len(projects)}, in scope: {', '.join(sorted(scope))}")
            print(f"Series mapped: {len(mapped)}, in scope: {len(targets)}")
            for name in COUNTS:
                print(f"{name.capitalize()}: {counts[name]}")
            print(f"Limit: {params['limit']}")
            _print_list("Series incomplete, the old stores lack what is named", sorted(incomplete))
            _print_list("Series mapped, but the PACS has no instance of them, nothing written", sorted(absent))
            _print_list("Failures", [failed[series_uid] for series_uid in sorted(failed)])
        if failed:
            raise RuntimeError(f"Migration failed for {len(failed)} of {len(targets)} series")

    def __init__(self, dag, name: str = "migrate-pacs-to-data-api", **kwargs):
        super().__init__(
            dag=dag, name=name, python_callable=self.start, execution_timeout=timedelta(hours=24), **kwargs
        )


def target_projects(mapped: list) -> list:
    """Of the projects dicom-web-filter maps a series to, those it gets an entity in: every one but the admin
    project, which only a series mapped to nothing else gets."""
    return [project for project in mapped if project != ADMIN_PROJECT] or mapped


async def dicomweb_entry(http: httpx.AsyncClient, url: str, instances: list, levels) -> dict:
    """The ``dicomweb`` entry of the series at ``url`` of dicom-web-filter from its listed ``instances``: they
    counted, and the header of the representative one."""
    sop_uid = representative(instances)["00080018"]["Value"][0]
    [header] = await _dicom_json(http, f"{url}/instances/{sop_uid}/metadata")
    return build_entry(header, len(instances), *levels)


def series_data(document: dict) -> dict:
    """The ``dicom-series`` entry from the series' OpenSearch document, with its one renamed key named back."""
    data = dict(document)
    if OPENSEARCH_BODYPART_KEY in data:
        data[BODYPART_KEY] = data.pop(OPENSEARCH_BODYPART_KEY)
    return data


def validation_entry(found: dict | None, report: str | None) -> dict | None:
    """The ``dicom-series-validation`` entry from what OpenSearch kept of the validator's summary and the report's
    name, None if neither is there. The upload's own entry without a summary has this form."""
    if not found and not report:
        return None
    entry = {"reports": [report] if report else [], "source": "DcmValidatorOperator"}
    if found:
        # Counts read from a report's HTML are strings, empty for none: the report labels only counts above zero.
        entry["error_count"] = int(found[ERRORS] or 0)
        entry["warning_count"] = int(found[WARNINGS] or 0)
        entry["validation_time"] = found[VALIDATED_AT]
    return entry


async def _mapping(http: httpx.AsyncClient, projects: dict) -> tuple:
    """``{series: study}`` and ``{series: [project short_id]}`` of all projects: whether admin is a target depends
    on the series' other projects."""
    studies, mapped = {}, defaultdict(list)
    for project in projects.values():
        rows = await _dicom_json(http, f"{ServicesSettings().dicom_web_filter_url}/projects/{project['id']}/data")
        for row in rows:
            studies[row["series_instance_uid"]] = row["study_instance_uid"]
            mapped[row["series_instance_uid"]].append(project["short_id"])
    return studies, mapped


async def _dicom_json(http: httpx.AsyncClient, url: str) -> list:
    token = get_project_user_access_token()
    response = await http.get(url, headers={"Authorization": f"Bearer {token}", "x-forwarded-access-token": token})
    response.raise_for_status()
    # A series the PACS has no instance of answers 204.
    if response.status_code == 204:
        return []
    answer = response.json()
    # dicom-web-filter answers 200 whatever the PACS answered, an error as a JSON object.
    if not isinstance(answer, list):
        raise ValueError(f"{url} answered {answer}")
    return answer


async def _document(index: str, series_uid: str) -> dict | None:
    """The series' document in the OpenSearch index, None if it has none."""
    found = await asyncio.to_thread(get_opensearch_client().get, index=index, id=series_uid, ignore=404)
    return found.get("_source")


async def _objects(minio: HelperMinioSessionManager, bucket: str, prefix: str) -> dict:
    """``{object name: last modified}`` of the bucket's objects whose names start with ``prefix``."""

    def listed():
        objects = minio.get_client().list_objects(bucket, prefix=prefix, recursive=True)
        return {item.object_name: item.last_modified for item in objects}

    return await asyncio.to_thread(listed)


def _read(minio: HelperMinioSessionManager, bucket: str, name: str) -> bytes:
    response = minio.get_client().get_object(bucket, name)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def _series_in_project(identifier: str, project_id: str) -> dict:
    return {
        "type": "group",
        "op": "and",
        "children": [
            {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": identifier},
            {"type": "filter", "field": "metadata.permissions.project", "op": "eq", "value": project_id},
        ],
    }


def _entries(entity: dict) -> dict:
    return {entry["key"]: entry for entry in entity["metadata"]}


def _missing_reports(validation: dict | None) -> list:
    """The reports the validation entry names without their artifact, which ingest names ``report-<stem>``."""
    if validation is None:
        return []
    uploaded = {artifact["id"] for artifact in validation["artifacts"]}
    return [
        name for name in validation["data"].get("reports", []) if f"report-{PurePosixPath(name).stem}" not in uploaded
    ]


def _has_thumbnail(series: dict) -> bool:
    return any(artifact["id"] == "thumbnail" for artifact in series["artifacts"])


def _modality(series: dict) -> str:
    return str(series["data"].get(DicomTags.modality_tag, "")).strip().upper()


def _print_list(title: str, items: list) -> None:
    more = [f"and {len(items) - LISTED} more"] if len(items) > LISTED else []
    print("\n  ".join([f"{title}: {len(items)}", *map(str, items[:LISTED]), *more]))
