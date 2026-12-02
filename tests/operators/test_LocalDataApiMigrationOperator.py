import asyncio
import copy
import importlib.util
import itertools
import json
import sys
import types
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import airflow  # noqa: F401  # loaded while requests is still real: mock_modules() replaces it
import httpx
import pytest

from .utils import PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
# the plugin package resolves only after the sys.path insert above
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator  # noqa: E402

OPERATOR_PATH = PLUGIN_DIR / "kaapana/operators/LocalDataApiMigrationOperator.py"
MODALITY_TAG = "00080060 Modality_keyword"
STUDY = "1.2"
RUN_IDENTIFIER = "workflow-task:service-migrate-pacs-to-data-api/run-1/migrate-pacs-to-data-api"
INGEST_SCHEMAS = {"permissions": {}, "dicom-series": {}, "dicom-series-validation": {}}
FOUND = {
    "00111002 ValidationErrors_integer": "",
    "00111003 ValidationWarnings_integer": "4",
    "00111004 ValidationDate_datetime": "2026-01-02 03:05:00.000000",
}
REPORT = "staticwebsiteresults/batch/{uid}/dicom-validator/results-service-process-incoming-dcm-260102030400000000.html"
ALICE = "a11ce000-0000-4000-8000-000000000001"
# The fake data-api's links per page, so that a few links take several pages.
LINKS_PAGE = 2


def _project(prefix, short_id):
    return {
        "id": f"{prefix}000000-0000-4000-8000-000000000001",
        "short_id": short_id,
        "opensearch_index": f"project_{short_id}",
        "s3_bucket": f"project-{short_id}",
    }


ADMIN, LUNG, LIVER = _project("ad", "admin"), _project("10", "lung"), _project("20", "liver")


def _status_error(status):
    request = httpx.Request("POST", "http://data-api/v1")
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(status, request=request))


def _matches(where, entity):
    """data-api's evaluation of the ``and`` group the operator sends."""
    if where["type"] == "group":
        return all(_matches(child, entity) for child in where["children"])
    if where["field"] == "alternative_identifiers":
        return where["value"] in entity.get("alternative_identifiers", [])
    _, key, field = where["field"].split(".")
    return any(e["data"].get(field) == where["value"] for e in entity["metadata"] if e["key"] == key)


class OldStores:
    """dicom-web-filter's mapping and PACS, the OpenSearch indices and the MinIO buckets, as ingest left them, and
    kaapana-backend's datasets with the access-information service's users."""

    def __init__(self):
        self.mapping, self.pacs, self.documents, self.objects = {}, {}, {}, {}
        # {(series UID, "instances" or "metadata"): the answer dicom-web-filter gives instead}
        self.answers = {}
        self.calls = []
        # kaapana-backend's datasets by project id and Keycloak's ids by username, or the answer instead.
        self.datasets, self.users = {}, {"alice": ALICE}
        # The requests to kaapana-backend and the access-information service, apart from ``calls``.
        self.asked = []

    def add(self, uid, projects=(LUNG,), numbers=(2, 1), modality="CT", document=True, thumbnail=True, report=True):
        """A series mapped to ``projects`` with instances of the InstanceNumbers ``numbers``; its document is in
        each project's index and the admin index, its thumbnail and report in each project's bucket, each naming
        the project it is kept for."""
        self.mapping[uid] = list(projects)
        self.pacs[uid] = [_instance(uid, f"{uid}.{n}", n, modality) for n in numbers]
        for project in {p["short_id"]: p for p in [*projects, ADMIN]}.values():
            bucket = project["s3_bucket"]
            if document:
                self.documents[project["opensearch_index"], uid] = _document(uid, project, modality)
            if thumbnail:
                self.objects[bucket, f"thumbnails/{uid}.png"] = (f"{bucket}/{uid}.png".encode(), _at(1))
            if report:
                self.objects[bucket, REPORT.format(uid=uid)] = (f"<html>{bucket}/{uid}".encode(), _at(1))

    def add_dataset(self, project, name, uids, access_level="project", username="alice"):
        self.datasets.setdefault(project["id"], []).append(
            {
                "name": name,
                "time_created": "2026-01-02T03:04:05Z",
                "time_updated": "2026-01-03T03:04:05Z",
                "username": username,
                "identifiers": list(uids),
                "access_level": access_level,
            }
        )

    def named(self, kind):
        return [call for call in self.calls if call[0] == kind]

    def handle_datasets(self, request):
        """kaapana-backend's ``GET /client/datasets/all``."""
        assert request.url.path == "/client/datasets/all"
        assert request.headers["x-forwarded-access-token"] == "token-1"
        project_id = json.loads(request.headers["project"])["id"]
        self.asked.append(("datasets", project_id))
        answer = self.datasets.get(project_id, [])
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def handle_user(self, request):
        """The access-information service's user lookup by username."""
        username = request.url.path.removeprefix("/users/username/")
        self.asked.append(("user", username))
        answer = self.users.get(username)
        if isinstance(answer, httpx.Response):
            return answer
        if answer is None:
            return httpx.Response(404, json={"detail": "User not found"})
        return httpx.Response(200, json={"id": answer, "username": username})

    def handle(self, request):
        """dicom-web-filter."""
        assert request.headers["authorization"] == "Bearer token-1"
        parts = request.url.path.strip("/").split("/")
        if parts[0] == "projects":
            if self.mapping is None:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json=[
                    {"series_instance_uid": uid, "study_instance_uid": STUDY, "description": "Dicom data"}
                    for uid, projects in self.mapping.items()
                    if parts[1] in [p["id"] for p in projects]
                ],
            )
        self.calls.append(("pacs", parts[-1], parts[3]))
        if (parts[3], parts[-1]) in self.answers:
            return self.answers[parts[3], parts[-1]]
        instances = self.pacs.get(parts[3], [])
        if parts[-1] == "instances":
            # dcm4chee's instance listing without includefield: no Modality, no names, no descriptions
            listed = [{tag: i[tag] for tag in ("00080018", "0020000E", "00200013")} for i in instances]
            return httpx.Response(200, json=listed) if listed else httpx.Response(204)
        return httpx.Response(200, json=[i for i in instances if i["00080018"]["Value"][0] == parts[-2]])

    def get(self, index, id, ignore):
        """OpenSearch."""
        assert ignore == 404
        self.calls.append(("opensearch", index, id))
        document = self.documents.get((index, id))
        return (
            {"_index": index, "_id": id, "found": False} if document is None else {"_source": copy.deepcopy(document)}
        )

    def get_client(self):
        return self

    def list_objects(self, bucket, prefix, recursive):
        """MinIO."""
        assert recursive
        self.calls.append(("minio-list", bucket, prefix))
        return [
            types.SimpleNamespace(object_name=name, last_modified=modified)
            for (b, name), (_, modified) in self.objects.items()
            if b == bucket and name.startswith(prefix)
        ]

    def get_object(self, bucket, name):
        self.calls.append(("minio-get", bucket, name))
        return MagicMock(read=lambda: self.objects[bucket, name][0])


def _instance(series_uid, sop_uid, number, modality):
    """An instance's header as the PACS answers it; SeriesDescription names the instance, so that an entry tells
    whose header it was built from."""
    return {
        "00080018": {"vr": "UI", "Value": [sop_uid]},
        "00080060": {"vr": "CS", "Value": [modality]},
        "0008103E": {"vr": "LO", "Value": [sop_uid]},
        "00100010": {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane"}]},
        "0020000D": {"vr": "UI", "Value": [STUDY]},
        "0020000E": {"vr": "UI", "Value": [series_uid]},
        "00200013": {"vr": "IS", "Value": [number]},
    }


def _document(uid, project, modality):
    return {
        "0020000E SeriesInstanceUID_keyword": uid,
        MODALITY_TAG: modality,
        "00120020 ClinicalTrialProtocolID_keyword": project["short_id"],
        "00000000 TimestampArrived_datetime": "2026-01-02 03:04:05.000000",
        "00000000 Tags_keyword": ["reviewed"],
        "00000000 PredictedBodypart_keyword": "Chest",
        "00111001 ValidationResults_object": dict(FOUND),
    }


def _at(day):
    return datetime(2026, 1, day, tzinfo=timezone.utc)


class DataApi:
    """data-api and storage-api over one state, as their clients answer. A call whose name is in ``fail`` raises the
    error given there once the call names a series in ``fail_series`` (default: any)."""

    base_url = "http://data-api"

    def __init__(self, schemas=INGEST_SCHEMAS):
        self.schemas = dict(schemas)
        self.entities, self.located, self.files = {}, {}, {}
        # {(source id, target id)} of the contains links
        self.links = set()
        self.fail, self.fail_series = {}, None
        self.calls = []
        self.ids = itertools.count(1)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def _record(self, name, entity_id, *rest):
        self.calls.append((name, entity_id, *rest))
        series = self.series_of(entity_id) if entity_id in self.entities else None
        if name in self.fail and (self.fail_series is None or series in self.fail_series):
            raise self.fail[name]

    def writes(self):
        return [call for call in self.calls if call[0] in ("create", "location", "attach", "artifact", "link")]

    async def list_metadata_keys(self):
        return list(self.schemas)

    async def get_metadata_schema(self, key):
        return self.schemas.get(key)

    async def register_metadata_schema(self, key, schema):
        self.calls.append(("schema", key))
        self.schemas[key] = schema

    async def ensure_entity(self, where, entity):
        self.calls.append(("ensure", None))
        match = next((e for e in self.entities.values() if _matches(where, e)), None)
        if match is not None:
            return {"created": False, "entity": copy.deepcopy(match)}
        entity_id = f"entity-{next(self.ids)}"
        self.entities[entity_id] = {**copy.deepcopy(entity), "id": entity_id}
        self._record("create", entity_id)
        return {"created": True, "entity": copy.deepcopy(self.entities[entity_id])}

    async def locations(self, entity_id):
        self.calls.append(("locations", entity_id))
        return [{"store": store, "locator": locator, "id": 1} for store, locator in self.located.get(entity_id, [])]

    async def register_location(self, entity_id, store, locator):
        self._record("location", entity_id)
        self.located.setdefault(entity_id, []).append((store, locator))

    async def attach_metadata(self, entity_id, key, data, artifacts=None):
        self._record("attach", entity_id, key)
        assert key in self.schemas
        metadata = self.entities[entity_id]["metadata"]
        metadata[:] = [entry for entry in metadata if entry["key"] != key]
        # As data-api: an artifact the replacing entry does not name is dropped.
        metadata.append({"key": key, "data": copy.deepcopy(data), "artifacts": list(artifacts or [])})
        return copy.deepcopy(self.entities[entity_id])

    async def upload_artifact(self, entity_id, key, artifact_id, content, *, filename=None, content_type=None):
        self._record("artifact", entity_id, key, artifact_id)
        entry = self.entry(entity_id, key)
        assert entry is not None, "data-api would create an empty entry"
        entry["artifacts"] = [a for a in entry["artifacts"] if a["id"] != artifact_id]
        entry["artifacts"].append({"id": artifact_id, "filename": filename, "content_type": content_type})
        self.files[entity_id, key, artifact_id] = content
        return copy.deepcopy(self.entities[entity_id])

    async def create_link(self, source_id, target_id):
        self._record("link", source_id, target_id)
        assert target_id in self.entities
        if (source_id, target_id) in self.links:
            raise _status_error(409)
        self.links.add((source_id, target_id))

    def handle(self, request):
        """``GET /entities/{id}/links``, outgoing contains links only, ``LINKS_PAGE`` a page."""
        assert request.headers["authorization"] == "Bearer token-1"
        _, _, source_id, _ = request.url.path.split("/")
        params = request.url.params
        assert (params["direction"], params["link_type"]) == ("outgoing", "contains")
        self.calls.append(("links", source_id))
        start = int(params.get("cursor", 0))
        targets = sorted(target for source, target in self.links if source == source_id)
        return httpx.Response(
            200,
            json={
                "items": [{"source_id": source_id, "target_id": t} for t in targets[start : start + LINKS_PAGE]],
                "next_cursor": str(start + LINKS_PAGE) if start + LINKS_PAGE < len(targets) else None,
            },
        )

    def add_dataset(self, project, name):
        """A dataset entity as ingest leaves it."""
        entity_id = f"entity-{next(self.ids)}"
        self.entities[entity_id] = {
            "id": entity_id,
            "alternative_identifiers": [],
            "metadata": [
                {"key": "dataset", "data": {"name": name}, "artifacts": []},
                {"key": "permissions", "data": {"project": project["id"], "owner": None}, "artifacts": []},
            ],
        }
        return entity_id

    def datasets(self):
        """``{(project id, name): entity id}`` of the dataset entities."""
        return {
            (self.project_of(e), self.entry(e, "dataset")["data"]["name"]): e
            for e in self.entities
            if self.entry(e, "dataset")
        }

    def contained(self, dataset_id):
        """``{(series UID, project id)}`` of the entities the dataset contains."""
        return {(self.series_of(t), self.project_of(t)) for s, t in self.links if s == dataset_id}

    def add(self, uid, project, entries=("dicom-series", "thumbnail", "dicom-series-validation", "dicomweb")):
        """An entity as ingest leaves it, with its location and the given ``entries`` only."""
        entity_id = f"entity-{next(self.ids)}"
        self.entities[entity_id] = {
            "id": entity_id,
            "alternative_identifiers": [f"dicom-series:{uid}", "workflow-task:ingest"],
            "metadata": [{"key": "permissions", "data": {"project": project["id"], "owner": None}, "artifacts": []}],
        }
        self.located[entity_id] = [("dcm4chee", {"study_uid": STUDY, "series_uid": uid})]
        for key in ("dicom-series", "dicom-series-validation", "dicomweb"):
            if key in entries:
                artifacts = [{"id": "thumbnail"}] if key == "dicom-series" and "thumbnail" in entries else []
                data = {MODALITY_TAG: "CT"} if key == "dicom-series" else {"by": "ingest"}
                self.entities[entity_id]["metadata"].append({"key": key, "data": data, "artifacts": artifacts})
        return entity_id

    def series_of(self, entity_id):
        """None for a dataset entity."""
        identifiers = self.entities[entity_id].get("alternative_identifiers")
        return identifiers[0].removeprefix("dicom-series:") if identifiers else None

    def project_of(self, entity_id):
        return self.entry(entity_id, "permissions")["data"]["project"]

    def by_target(self):
        """``{(series UID, project id): entity id}``."""
        return {(self.series_of(e), self.project_of(e)): e for e in self.entities}

    def entry(self, entity_id, key):
        return next((e for e in self.entities[entity_id]["metadata"] if e["key"] == key), None)

    def keys(self, entity_id):
        return {entry["key"] for entry in self.entities[entity_id]["metadata"]}


class YieldingDataApi(DataApi):
    """Lets the other series run while it answers, as a real request does."""

    async def ensure_entity(self, where, entity):
        await asyncio.sleep(0)
        return await super().ensure_entity(where, entity)

    async def locations(self, entity_id):
        await asyncio.sleep(0)
        return await super().locations(entity_id)


@pytest.fixture
def migrate(monkeypatch):
    """``migrate(old, new, **params)`` runs the operator over the old stores into the data-api state ``new``."""
    monkeypatch.setitem(sys.modules, "data_api", types.SimpleNamespace(DataClient=None, StorageClient=None))
    monkeypatch.setitem(
        sys.modules,
        "kaapanapy.helper.HelperOpensearch",
        types.SimpleNamespace(DicomTags=MagicMock(modality_tag=MODALITY_TAG)),
    )
    monkeypatch.setitem(
        sys.modules,
        "kaapanapy.helper.HelperMinioSessionManager",
        types.SimpleNamespace(HelperMinioSessionManager=None),
    )
    spec = importlib.util.spec_from_file_location("local_data_api_migration_operator", OPERATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "get_project_user_access_token", lambda: "token-1")
    monkeypatch.setattr(
        module,
        "ServicesSettings",
        lambda: types.SimpleNamespace(
            dicom_web_filter_url="http://filter", kaapana_backend_url="http://backend", aii_url="http://aii"
        ),
    )
    monkeypatch.setattr(module, "_projects_by_short_id", lambda: {p["short_id"]: p for p in (ADMIN, LUNG, LIVER)})
    real_async_client = httpx.AsyncClient

    def run(old, new, **params):
        run.constructed = {}
        for client in ("DataClient", "StorageClient"):
            monkeypatch.setattr(
                module, client, lambda name=client, **kwargs: run.constructed.update({name: kwargs}) or new
            )
        monkeypatch.setattr(module, "get_opensearch_client", lambda: old)
        monkeypatch.setattr(module, "HelperMinioSessionManager", lambda: old)
        services = {"backend": old.handle_datasets, "aii": old.handle_user, "data-api": new.handle}
        transport = httpx.MockTransport(lambda request: services.get(request.url.host, old.handle)(request))
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_async_client(transport=transport, **kwargs))
        with patch.object(KaapanaPythonBaseOperator, "__init__", lambda self, **kwargs: None):
            op = module.LocalDataApiMigrationOperator(dag=None)
        op.task_id = "migrate-pacs-to-data-api"
        dag_run = types.SimpleNamespace(dag_id="service-migrate-pacs-to-data-api", run_id="run-1", conf={})
        op.start(ds=None, dag_run=dag_run, params={"limit": None, "projects": [], **params})

    run.module = module
    return run


def report(out, title):
    """The series a list of the report names."""
    lines = out.split(f"{title}: ")[1].splitlines()
    return [line.strip() for line in lines[1 : int(lines[0]) + 1]]


def test_a_series_gets_an_entity_per_mapped_project_and_admin_only_when_alone(migrate):
    old, new = OldStores(), DataApi()
    for uid, projects in {"1.2.1": [ADMIN, LUNG, LIVER], "1.2.2": [ADMIN, LUNG], "1.2.3": [ADMIN]}.items():
        old.add(uid, projects)

    migrate(old, new)

    assert set(new.by_target()) == {
        ("1.2.1", LUNG["id"]),
        ("1.2.1", LIVER["id"]),
        ("1.2.2", LUNG["id"]),
        ("1.2.3", ADMIN["id"]),
    }


def test_a_series_gets_what_ingest_writes_read_from_the_old_stores(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG])

    migrate(old, new)

    [entity_id] = new.entities
    entity = new.entities[entity_id]
    assert entity["alternative_identifiers"] == ["dicom-series:1.2.1", RUN_IDENTIFIER]
    assert new.entry(entity_id, "permissions")["data"] == {"project": LUNG["id"], "owner": None}
    assert new.located[entity_id] == [("dcm4chee", {"study_uid": STUDY, "series_uid": "1.2.1"})]
    assert new.entry(entity_id, "dicomweb")["data"] == {
        "StudyInstanceUID": STUDY,
        "PatientName": "Doe^Jane",
        "SeriesInstanceUID": "1.2.1",
        "Modality": "CT",
        "SeriesDescription": "1.2.1.1",
        "NumberOfSeriesRelatedInstances": 2,
    }
    # The project's document, with the key LocalJson2MetaOperator renamed named back.
    expected = _document("1.2.1", LUNG, "CT")
    expected["predicted_bodypart_string"] = expected.pop("00000000 PredictedBodypart_keyword")
    assert new.entry(entity_id, "dicom-series")["data"] == expected
    assert new.entry(entity_id, "dicom-series")["artifacts"] == [
        {"id": "thumbnail", "filename": "1.2.1.png", "content_type": "image/png"}
    ]
    assert new.files[entity_id, "dicom-series", "thumbnail"] == b"project-lung/1.2.1.png"
    report_name = REPORT.format(uid="1.2.1").rsplit("/", 1)[1]
    assert new.entry(entity_id, "dicom-series-validation") == {
        "key": "dicom-series-validation",
        "data": {
            "reports": [report_name],
            "source": "DcmValidatorOperator",
            "error_count": 0,
            "warning_count": 4,
            # Kept with a report, so Europe/Berlin wall time: written as UTC.
            "validation_time": "2026-01-02 02:05:00.000000",
        },
        "artifacts": [{"id": f"report-{report_name[:-5]}", "filename": report_name, "content_type": "text/html"}],
    }
    assert new.files[entity_id, "dicom-series-validation", f"report-{report_name[:-5]}"] == b"<html>project-lung/1.2.1"


def test_each_entity_gets_what_its_own_project_kept(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG, LIVER])

    migrate(old, new)

    assert len(new.entities) == 2
    for (_, project_id), entity_id in new.by_target().items():
        project = next(p for p in (LUNG, LIVER) if p["id"] == project_id)
        bucket = project["s3_bucket"]
        assert (
            new.entry(entity_id, "dicom-series")["data"]["00120020 ClinicalTrialProtocolID_keyword"]
            == (project["short_id"])
        )
        assert new.files[entity_id, "dicom-series", "thumbnail"] == f"{bucket}/1.2.1.png".encode()
        [artifact] = new.entry(entity_id, "dicom-series-validation")["artifacts"]
        assert new.files[entity_id, "dicom-series-validation", artifact["id"]] == f"<html>{bucket}/1.2.1".encode()
    # The admin index and bucket hold the series too, but admin is no target.
    assert {call[1] for call in old.named("opensearch")} == {"project_lung", "project_liver"}
    assert {call[1] for call in old.calls if call[0].startswith("minio")} == {"project-lung", "project-liver"}


def test_the_viewers_entry_and_location_come_right_after_the_entity(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")

    migrate(old, new)

    assert [call[0] for call in new.writes()][:3] == ["create", "location", "attach"]
    assert new.writes()[2][2] == "dicomweb"


def test_the_dicomweb_entry_is_read_once_per_series_from_the_representative_header(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [LUNG, LIVER], numbers=(3, 2, 5))

    migrate(old, new)

    entries = [new.entry(e, "dicomweb")["data"] for e in new.entities]
    assert len(entries) == 2 and entries[0] == entries[1]
    assert (entries[0]["SeriesDescription"], entries[0]["NumberOfSeriesRelatedInstances"]) == ("1.2.1.2", 3)
    assert old.named("pacs") == [("pacs", "instances", "1.2.1"), ("pacs", "metadata", "1.2.1")]


def test_a_complete_series_costs_its_listing_and_two_requests_per_entity(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [LUNG, LIVER])
    old.add("1.2.2", [ADMIN])
    migrate(old, new)
    entities, calls = copy.deepcopy(new.entities), len(new.calls)
    old.calls.clear()
    capsys.readouterr()

    migrate(old, new)

    assert new.entities == entities
    assert old.calls == [("pacs", "instances", "1.2.1"), ("pacs", "instances", "1.2.2")]
    assert sorted(call[0] for call in new.calls[calls:]) == ["ensure"] * 3 + ["locations"] * 3
    out = capsys.readouterr().out
    assert "Series complete, nothing written: 2" in out and "Series written to: 0" in out


def test_an_entity_ingest_left_without_its_dicomweb_entry_gets_only_that(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    entity_id = new.add("1.2.1", LUNG, entries=("dicom-series", "thumbnail", "dicom-series-validation"))
    before = copy.deepcopy(new.entities[entity_id]["metadata"])

    migrate(old, new)

    assert [call[:3] for call in new.writes()] == [("attach", entity_id, "dicomweb")]
    assert new.entities[entity_id]["metadata"][:-1] == before


def test_a_missing_location_is_registered_and_a_present_one_left_alone(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add("1.2.2")
    without = new.add("1.2.1", LUNG)
    new.located[without] = [("other-store", {"study_uid": STUDY, "series_uid": "1.2.1"})]
    with_one = new.add("1.2.2", LUNG)

    migrate(old, new)

    assert new.writes() == [("location", without)]
    assert new.located[with_one] == [("dcm4chee", {"study_uid": STUDY, "series_uid": "1.2.2"})]


def test_a_series_without_an_opensearch_document_is_visible_and_listed_as_incomplete(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG], document=False)

    migrate(old, new)

    [entity_id] = new.entities
    assert new.keys(entity_id) == {"permissions", "dicomweb", "dicom-series-validation"}
    report_name = REPORT.format(uid="1.2.1").rsplit("/", 1)[1]
    assert new.entry(entity_id, "dicom-series-validation")["data"] == {
        "reports": [report_name],
        "source": "DcmValidatorOperator",
    }
    out = capsys.readouterr().out
    assert report(out, "Series incomplete, the old stores lack what is named") == [
        "1.2.1 in lung: dicom-series, no OpenSearch document"
    ]


@pytest.mark.parametrize("modality, listed", [("CT", ["1.2.1 in lung: thumbnail, none in MinIO"]), ("SR", [])])
def test_a_thumbnail_missing_in_minio_leaves_the_series_incomplete_unless_its_modality_has_none(
    migrate, capsys, modality, listed
):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", modality=modality, thumbnail=False)

    migrate(old, new)

    [entity_id] = new.entities
    assert {"dicom-series", "dicom-series-validation", "dicomweb"} <= new.keys(entity_id)
    assert report(capsys.readouterr().out, "Series incomplete, the old stores lack what is named") == listed
    # MinIO is asked only for a thumbnail the modality has.
    assert any(call[2] == "thumbnails/1.2.1.png" for call in old.named("minio-list")) == bool(listed)


def test_a_project_document_without_a_validation_result_takes_the_admin_documents(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG], report=False)
    del old.documents["project_lung", "1.2.1"]["00111001 ValidationResults_object"]
    # As the validator itself writes it into the admin index when it wrote no HTML report.
    old.documents["project_admin", "1.2.1"]["00111001 ValidationResults_object"] = {
        "00111002 ValidationErrors_integer": 0,
        "00111003 ValidationWarnings_integer": 0,
        "00111004 ValidationDate_datetime": "2026-01-02 03:05:00.000000",
    }

    migrate(old, new)

    [entity_id] = new.entities
    assert new.entry(entity_id, "dicom-series-validation") == {
        "key": "dicom-series-validation",
        "data": {
            "reports": [],
            "source": "DcmValidatorOperator",
            "error_count": 0,
            "warning_count": 0,
            "validation_time": "2026-01-02 03:05:00.000000",
        },
        "artifacts": [],
    }


def test_a_validation_time_kept_with_a_report_follows_berlin_summer_time(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.documents["project_lung", "1.2.1"]["00111001 ValidationResults_object"] = {
        **FOUND,
        "00111004 ValidationDate_datetime": "2026-07-02 03:05:00.000000",
    }

    migrate(old, new)

    [entity_id] = new.entities
    assert new.entry(entity_id, "dicom-series-validation")["data"]["validation_time"] == "2026-07-02 01:05:00.000000"


def test_a_series_without_any_validation_result_is_listed_as_incomplete(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN], report=False)
    old.documents["project_admin", "1.2.1"]["00111001 ValidationResults_object"] = None

    migrate(old, new)

    [entity_id] = new.entities
    assert "dicom-series-validation" not in new.keys(entity_id)
    assert report(capsys.readouterr().out, "Series incomplete, the old stores lack what is named") == [
        "1.2.1 in admin: dicom-series-validation, no validation result in OpenSearch or MinIO"
    ]


def test_the_newest_report_is_the_artifact(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    older = "staticwebsiteresults/batch/1.2.1/dicom-validator/results-service-process-incoming-dcm-26.html"
    old.objects["project-lung", older] = (b"older", _at(2))
    old.objects["project-lung", "staticwebsiteresults/batch/1.2.1/dicom-validator/notes.txt"] = (b"text", _at(3))
    old.objects["project-lung", REPORT.format(uid="1.2.1")] = (b"newest", _at(4))

    migrate(old, new)

    [entity_id] = new.entities
    [artifact] = new.entry(entity_id, "dicom-series-validation")["artifacts"]
    assert new.files[entity_id, "dicom-series-validation", artifact["id"]] == b"newest"


@pytest.mark.parametrize(
    "restriction, expected",
    [
        (["admin"], {("1.2.3", ADMIN["id"])}),
        (["lung"], {("1.2.1", LUNG["id"]), ("1.2.2", LUNG["id"])}),
        (["liver", "admin"], {("1.2.1", LIVER["id"]), ("1.2.3", ADMIN["id"])}),
    ],
    ids=["admin", "one", "two"],
)
def test_a_project_restriction_drops_targets_and_never_makes_admin_one(migrate, restriction, expected):
    old, new = OldStores(), DataApi()
    for uid, projects in {"1.2.1": [ADMIN, LUNG, LIVER], "1.2.2": [ADMIN, LUNG], "1.2.3": [ADMIN]}.items():
        old.add(uid, projects)

    migrate(old, new, projects=restriction)

    assert set(new.by_target()) == expected


def test_an_unknown_project_in_the_restriction_fails_before_anything_is_written(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    with pytest.raises(AssertionError, match=r"Unknown projects \['nope'\]"):
        migrate(old, new, projects=["lung", "nope"])

    assert not new.calls


def test_the_limit_counts_only_the_series_written_to(migrate, capsys):
    old, new = OldStores(), DataApi()
    for n in range(1, 6):
        old.add(f"1.2.{n}")
    for uid in ("1.2.1", "1.2.3"):
        new.add(uid, LUNG)

    migrate(old, new, limit=2)

    assert {uid for uid, _ in new.by_target()} == {"1.2.1", "1.2.2", "1.2.3", "1.2.4"}
    out = capsys.readouterr().out
    assert "Series written to: 2" in out and "Series complete, nothing written: 2" in out
    assert "Series left for a later run: 1" in out


def test_a_series_failing_before_it_is_written_to_does_not_count_for_the_limit(migrate, capsys):
    old, new = OldStores(), DataApi()
    for n in range(1, 5):
        old.add(f"1.2.{n}")
    # dicom-web-filter passes on the PACS's error with 200: the first fails on its listing, the second only after
    # its entity was created.
    error = {"errorMessage": "Read timed out"}
    old.answers["1.2.1", "instances"] = httpx.Response(200, json=error)
    old.answers["1.2.2", "metadata"] = httpx.Response(200, json=error)

    with pytest.raises(RuntimeError, match="Migration failed for 2 of 4 series"):
        migrate(old, new, limit=2)

    assert {uid for uid, _ in new.by_target()} == {"1.2.2", "1.2.3"}
    out = capsys.readouterr().out
    assert report(out, "Failures") == [
        f"1.2.1: ValueError: http://filter/studies/1.2/series/1.2.1/instances answered {error}",
        f"1.2.2: ValueError: http://filter/studies/1.2/series/1.2.2/instances/1.2.2.1/metadata answered {error}",
    ]
    assert "Series written to: 2" in out and "Series left for a later run: 1" in out


def test_a_limit_below_the_concurrency_writes_although_the_first_series_are_complete(migrate, capsys):
    old, new = OldStores(), YieldingDataApi()
    for n in range(1, 6):
        old.add(f"1.2.{n}")
    new.add("1.2.1", LUNG)
    new.add("1.2.2", LUNG)

    migrate(old, new, limit=2)

    out = capsys.readouterr().out
    assert "Series complete, nothing written: 2" in out and "Series written to: 2" in out


def test_a_series_is_left_for_a_later_run_only_when_no_slot_can_come_back(migrate, capsys):
    old, new = OldStores(), YieldingDataApi()
    for n in range(10, 30):
        old.add(f"1.2.{n}")
        if n > 10:
            new.add(f"1.2.{n}", LUNG)

    migrate(old, new, limit=4)

    out = capsys.readouterr().out
    assert "Series written to: 1" in out and "Series complete, nothing written: 19" in out
    assert "Series left for a later run: 0" in out


def test_a_series_waits_for_the_slot_of_a_complete_series_still_in_flight(migrate, capsys):
    class Slow(DataApi):
        """The complete second series answers late: the others wait on its slot after the first was written to."""

        async def locations(self, entity_id):
            if self.series_of(entity_id) == "1.2.11":
                await asyncio.sleep(0.05)
            return await super().locations(entity_id)

    old, new = OldStores(), Slow()
    for n in range(10, 16):
        old.add(f"1.2.{n}")
        if n > 10:
            new.add(f"1.2.{n}", LUNG)

    migrate(old, new, limit=2)

    out = capsys.readouterr().out
    assert "Series left for a later run: 0" in out
    assert "Series written to: 1" in out


def test_a_run_writes_to_exactly_as_many_series_as_the_limit(migrate, capsys):
    old, new = OldStores(), YieldingDataApi()
    for n in range(10, 20):
        old.add(f"1.2.{n}")

    migrate(old, new, limit=6)

    out = capsys.readouterr().out
    assert len(new.entities) == 6
    assert "Series written to: 6" in out and "Series left for a later run: 4" in out


def test_a_report_whose_upload_failed_is_uploaded_by_the_next_run(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", modality="SR", thumbnail=False)
    new.fail["artifact"] = _status_error(500)
    with pytest.raises(RuntimeError, match="Migration failed for 1 of 1 series"):
        migrate(old, new)
    [entity_id] = new.entities
    name = REPORT.format(uid="1.2.1").rsplit("/", 1)[1]
    assert new.entry(entity_id, "dicom-series-validation")["data"]["reports"] == [name]
    new.fail.clear()
    capsys.readouterr()
    writes = len(new.writes())

    migrate(old, new)

    assert new.writes()[writes:] == [("artifact", entity_id, "dicom-series-validation", f"report-{name[:-5]}")]
    assert new.files[entity_id, "dicom-series-validation", f"report-{name[:-5]}"] == b"<html>project-lung/1.2.1"
    assert "Series written to: 1" in capsys.readouterr().out
    migrate(old, new)
    assert "Series complete, nothing written: 1" in capsys.readouterr().out


def test_a_series_the_pacs_has_no_instance_of_gets_nothing_and_is_no_failure(migrate, capsys):
    old, new = OldStores(), DataApi()
    for uid in ("1.2.1", "1.2.2", "1.2.3", "1.2.4"):
        old.add(uid, [LUNG, LIVER] if uid != "1.2.4" else [LUNG])
    # dicom-web-filter still maps them; ingest made an entity of the second and a complete one of the fourth before
    # the PACS lost them.
    old.pacs["1.2.1"] = old.pacs["1.2.2"] = old.pacs["1.2.4"] = []
    new.add("1.2.2", LUNG, entries=("dicom-series", "thumbnail", "dicom-series-validation"))
    new.add("1.2.4", LUNG)
    before = copy.deepcopy(new.entities)

    migrate(old, new)

    assert {uid for uid, _ in new.by_target()} == {"1.2.2", "1.2.3", "1.2.4"}
    assert {e: new.entities[e] for e in before} == before
    assert {new.series_of(call[1]) for call in new.writes()} == {"1.2.3"}
    out = capsys.readouterr().out
    assert report(out, "Series mapped, but the PACS has no instance of them, nothing written") == [
        "1.2.1",
        "1.2.2",
        "1.2.4",
    ]
    assert "Series complete, nothing written: 0" in out and "Failures: 0" in out


def test_a_failing_series_is_listed_and_the_others_go_on(migrate, capsys):
    old, new = OldStores(), DataApi()
    for uid in ("1.2.1", "1.2.2", "1.2.3"):
        old.add(uid)
    new.fail["location"], new.fail_series = _status_error(500), {"1.2.2"}

    with pytest.raises(RuntimeError, match="Migration failed for 1 of 3 series"):
        migrate(old, new)

    assert all("dicomweb" in new.keys(e) for e in new.entities if new.series_of(e) != "1.2.2")
    assert report(capsys.readouterr().out, "Failures") == ["1.2.2: HTTPStatusError: boom"]


def test_an_unreachable_service_stops_the_pass(migrate, capsys):
    old, new = OldStores(), DataApi()
    for n in range(1, 9):
        old.add(f"1.2.{n}")
    new.fail["location"] = httpx.ConnectError("storage-api down")

    with pytest.raises(RuntimeError, match=r"Migration failed for \d of 8 series"):
        migrate(old, new)

    out = capsys.readouterr().out
    failures = report(out, "Failures")
    # The series in flight when it went down fail; the rest are not started.
    assert 1 <= len(failures) <= migrate.module.CONCURRENCY
    assert f"Series not processed, a service is unreachable: {8 - len(failures)}" in out


def test_without_the_ingest_schemas_nothing_is_written(migrate):
    old, new = OldStores(), DataApi(schemas={"permissions": {}})
    old.add("1.2.1")

    with pytest.raises(AssertionError, match=r"No schema registered for \['dicom-series', 'dicom-series-validation'\]"):
        migrate(old, new)

    assert not new.calls


def test_the_dicomweb_schema_is_registered_as_ingest_registers_it(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")

    migrate(old, new)

    module = migrate.module
    expected = module.entry_schema(*module.entry_attributes(module.STUDY_ATTRIBUTES, module.SERIES_ATTRIBUTES))
    assert new.schemas["dicomweb"] == expected and ("schema", "dicomweb") in new.calls


def test_a_uid_storage_api_refuses_fails_the_series_before_it_is_written(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add("1.2.x")

    with pytest.raises(RuntimeError, match="Migration failed for 1 of 2 series"):
        migrate(old, new)

    assert set(new.by_target()) == {("1.2.1", LUNG["id"])}


def test_the_report_is_printed_when_the_pass_cannot_start(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.mapping = None

    with pytest.raises(httpx.HTTPStatusError):
        migrate(old, new)

    out = capsys.readouterr().out
    assert "Series mapped: 0, in scope: 0" in out and "Failures: 0" in out


def test_the_clients_ask_kaapanapy_for_a_token_per_request(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")

    migrate(old, new)

    token = migrate.module.get_project_user_access_token
    assert migrate.constructed == {"DataClient": {"access_token": token}, "StorageClient": {"access_token": token}}


def test_the_report_names_at_most_a_hundred_series_of_a_list(migrate, capsys):
    old, new = OldStores(), DataApi()
    for n in range(102):
        old.add(f"1.2.{n}", document=False)

    migrate(old, new)

    listed = capsys.readouterr().out.split("Series incomplete, the old stores lack what is named: 102\n")[1]
    assert listed.splitlines()[0] == "  1.2.0 in lung: dicom-series, no OpenSearch document"
    assert listed.splitlines()[100] == "  and 2 more"


DEFERRED = "Datasets left for a later run, their members unresolved"


def _source(name, access_level="project"):
    """The report entry's ``source`` of alice's dataset as ``OldStores.add_dataset`` makes it."""
    return {
        "name": name,
        "access_level": access_level,
        "username": "alice",
        "sub": ALICE,
        "created": "2026-01-02T03:04:05Z",
        "updated": "2026-01-03T03:04:05Z",
    }


def test_a_project_dataset_keeps_its_name_and_contains_its_series(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add("1.2.2")
    old.add_dataset(LUNG, "lung-ct", ["1.2.1", "1.2.2"])

    migrate(old, new)

    assert set(new.datasets()) == {(LUNG["id"], "lung-ct")}
    dataset_id = new.datasets()[LUNG["id"], "lung-ct"]
    assert new.entry(dataset_id, "permissions")["data"] == {"project": LUNG["id"], "owner": None}
    assert new.contained(dataset_id) == {("1.2.1", LUNG["id"]), ("1.2.2", LUNG["id"])}
    # Filed under no collection, unlike ingest's datasets.
    assert not any(target == dataset_id for _, target in new.links)
    data = new.entry(dataset_id, "migration-report")["data"]
    assert data == {
        "migrated_at": data["migrated_at"],
        "source": _source("lung-ct"),
        "series": {"listed": 2, "linked": 2},
        "outside_project": [],
        "missing": [],
    }
    assert datetime.fromisoformat(data["migrated_at"]).tzinfo == timezone.utc
    assert new.schemas["migration-report"] == migrate.module.REPORT_SCHEMA


def test_a_private_dataset_becomes_a_project_dataset_named_after_and_owned_by_its_user(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add_dataset(LUNG, "lung", ["1.2.1"])
    old.add_dataset(LUNG, "lung", ["1.2.1"], access_level="private")
    old.add_dataset(LUNG, "solo", ["1.2.1"], access_level="private")

    migrate(old, new)

    assert set(new.datasets()) == {(LUNG["id"], "lung"), (LUNG["id"], "lung (alice)"), (LUNG["id"], "solo (alice)")}
    private = new.datasets()[LUNG["id"], "lung (alice)"]
    assert new.entry(private, "permissions")["data"] == {"project": LUNG["id"], "owner": ALICE}
    assert new.entry(private, "migration-report")["data"]["source"] == _source("lung", "private")
    assert new.entry(new.datasets()[LUNG["id"], "lung"], "permissions")["data"]["owner"] is None
    assert old.asked.count(("user", "alice")) == 1


@pytest.mark.parametrize("access_level, username", [("private", "bob"), ("project", None)], ids=["gone", "ingest"])
def test_a_dataset_whose_user_keycloak_does_not_know_has_no_owner_and_no_sub(migrate, access_level, username):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add_dataset(LUNG, "lung", ["1.2.1"], access_level=access_level, username=username)

    migrate(old, new)

    [dataset_id] = new.datasets().values()
    assert new.entry(dataset_id, "permissions")["data"]["owner"] is None
    assert new.entry(dataset_id, "migration-report")["data"]["source"]["sub"] is None
    # kaapana-backend names no user for the datasets ingest made.
    assert [call for call in old.asked if call[0] == "user"] == ([("user", username)] if username else [])


def test_a_dataset_entity_of_the_name_in_the_project_is_used_and_gets_only_the_missing_links(migrate):
    old, new = OldStores(), DataApi()
    for uid in ("1.2.1", "1.2.2", "1.2.3"):
        old.add(uid)
    old.add_dataset(LUNG, "lung-ct", ["1.2.1", "1.2.2", "1.2.3"])
    ingested = new.add("1.2.1", LUNG)
    dataset_id = new.add_dataset(LUNG, "lung-ct")
    new.links.add((dataset_id, ingested))
    new.add_dataset(LIVER, "lung-ct")

    migrate(old, new)

    assert len(new.datasets()) == 2 and new.datasets()[LUNG["id"], "lung-ct"] == dataset_id
    assert new.contained(dataset_id) == {(uid, LUNG["id"]) for uid in ("1.2.1", "1.2.2", "1.2.3")}
    assert sorted(new.series_of(call[2]) for call in new.writes() if call[0] == "link") == ["1.2.2", "1.2.3"]


def test_a_member_is_linked_in_the_project_else_to_each_entity_elsewhere_else_named_missing(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN])
    old.add("1.2.2", [ADMIN, LUNG])
    old.add("1.2.3", [LUNG, LIVER])
    old.add("1.2.4", [ADMIN, LUNG])
    old.pacs["1.2.4"] = []
    # 1.2.5 is mapped to no project.
    old.add_dataset(ADMIN, "all", ["1.2.1", "1.2.2", "1.2.3", "1.2.4", "1.2.5"])

    migrate(old, new)

    dataset_id = new.datasets()[ADMIN["id"], "all"]
    assert new.contained(dataset_id) == {
        ("1.2.1", ADMIN["id"]),
        ("1.2.2", LUNG["id"]),
        ("1.2.3", LUNG["id"]),
        ("1.2.3", LIVER["id"]),
    }
    data = new.entry(dataset_id, "migration-report")["data"]
    assert data["series"] == {"listed": 5, "linked": 3}
    assert (data["outside_project"], data["missing"]) == (["1.2.2", "1.2.3"], ["1.2.4", "1.2.5"])
    out = capsys.readouterr().out
    assert "Datasets with members outside their project: 1" in out
    assert "Datasets with members on the platform nowhere: 1" in out


def test_a_migrated_dataset_costs_its_lookup_and_link_pages_and_is_written_nothing(migrate, capsys):
    old, new = OldStores(), DataApi()
    for uid in ("1.2.1", "1.2.2", "1.2.3"):
        old.add(uid)
    old.add_dataset(LUNG, "lung-ct", ["1.2.1", "1.2.2", "1.2.3"])
    old.add_dataset(LUNG, "lung", ["1.2.1"], access_level="private")
    migrate(old, new)
    entities, links, calls = copy.deepcopy(new.entities), set(new.links), len(new.calls)
    old.asked.clear()
    capsys.readouterr()

    migrate(old, new)

    assert (new.entities, new.links) == (entities, links)
    # Three series, and two datasets of three links (two pages) and one (one page).
    assert sorted(call[0] for call in new.calls[calls:]) == ["ensure"] * 5 + ["links"] * 3 + ["locations"] * 3
    assert sorted(old.asked) == sorted([("datasets", p["id"]) for p in (ADMIN, LUNG, LIVER)] + [("user", "alice")])
    out = capsys.readouterr().out
    assert "Datasets migrated or changed: 0" in out and "Datasets unchanged: 2" in out


def test_a_series_that_left_the_dataset_keeps_its_link_and_the_report_entry_follows(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add("1.2.2")
    old.add_dataset(LUNG, "lung-ct", ["1.2.1", "1.2.2"])
    migrate(old, new)
    old.datasets[LUNG["id"]][0]["identifiers"] = ["1.2.1"]
    writes = len(new.writes())

    migrate(old, new)

    dataset_id = new.datasets()[LUNG["id"], "lung-ct"]
    assert new.writes()[writes:] == [("attach", dataset_id, "migration-report")]
    assert len(new.contained(dataset_id)) == 2
    assert new.entry(dataset_id, "migration-report")["data"]["series"] == {"listed": 1, "linked": 1}


def test_a_dataset_with_a_series_this_run_did_not_migrate_is_left_for_a_later_run(migrate, capsys):
    old, new = OldStores(), DataApi()
    for uid in ("1.2.1", "1.2.2", "1.2.3"):
        old.add(uid)
    old.add_dataset(LUNG, "lung-ct", ["1.2.1", "1.2.2", "1.2.3"])
    # The first fails before it is written to, the second takes the limit's slot, the third is left.
    old.answers["1.2.1", "instances"] = httpx.Response(200, json={"errorMessage": "Read timed out"})

    with pytest.raises(RuntimeError, match="Migration failed for 1 of 3 series; dataset failures: 0"):
        migrate(old, new, limit=1)

    assert not new.datasets()
    assert report(capsys.readouterr().out, DEFERRED) == [
        "lung: lung-ct, members 1 failed in this run before its entity was made, 1 not processed in this run"
    ]


def test_a_series_failing_after_its_entity_was_made_holds_back_only_datasets_needing_another(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG, LIVER])
    # Its lung entity is there, the request creating its liver entity fails.
    new.add("1.2.1", LUNG)
    new.fail["create"], new.fail_series = _status_error(500), {"1.2.1"}
    old.add_dataset(LUNG, "lung-ct", ["1.2.1"])
    old.add_dataset(ADMIN, "all", ["1.2.1"])

    with pytest.raises(RuntimeError, match="Migration failed for 1 of 1 series; dataset failures: 0"):
        migrate(old, new)

    assert set(new.datasets()) == {(LUNG["id"], "lung-ct")}
    assert new.contained(new.datasets()[LUNG["id"], "lung-ct"]) == {("1.2.1", LUNG["id"])}
    assert report(capsys.readouterr().out, DEFERRED) == [
        "admin: all, members 1 failed in this run before its entity was made"
    ]


def test_a_series_failing_after_all_its_entities_were_made_holds_back_no_dataset(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG, LIVER])
    old.add("1.2.2", [ADMIN, LUNG, LIVER])
    # Without a Modality its dicomweb entry cannot be built: it fails in lung on every run, before liver's steps.
    for instance in old.pacs["1.2.1"]:
        del instance["00080060"]
    for project, name in ((LUNG, "lung"), (LIVER, "liver"), (ADMIN, "all")):
        old.add_dataset(project, name, ["1.2.1", "1.2.2"])

    with pytest.raises(RuntimeError, match="Migration failed for 1 of 2 series; dataset failures: 0"):
        migrate(old, new)

    assert {("1.2.1", LUNG["id"]), ("1.2.1", LIVER["id"])} <= set(new.by_target())
    datasets = new.datasets()
    assert set(datasets) == {(LUNG["id"], "lung"), (LIVER["id"], "liver"), (ADMIN["id"], "all")}
    for project, name in ((LUNG, "lung"), (LIVER, "liver")):
        assert new.contained(datasets[project["id"], name]) == {("1.2.1", project["id"]), ("1.2.2", project["id"])}
    admin = datasets[ADMIN["id"], "all"]
    assert new.contained(admin) == {(uid, p["id"]) for uid in ("1.2.1", "1.2.2") for p in (LUNG, LIVER)}
    assert new.entry(admin, "migration-report")["data"]["outside_project"] == ["1.2.1", "1.2.2"]
    out = capsys.readouterr().out
    [failure] = report(out, "Failures")
    assert failure.startswith("1.2.1: ")
    assert report(out, DEFERRED) == []


def test_a_link_made_since_the_links_were_read_is_taken_as_made(migrate, capsys):
    class Racing(DataApi):
        """Ingest links the series between the operator's read of the links and its own request."""

        async def create_link(self, source_id, target_id):
            self.links.add((source_id, target_id))
            await super().create_link(source_id, target_id)

    old, new = OldStores(), Racing()
    old.add("1.2.1")
    old.add_dataset(LUNG, "lung-ct", ["1.2.1"])

    migrate(old, new)

    dataset_id = new.datasets()[LUNG["id"], "lung-ct"]
    assert new.entry(dataset_id, "migration-report")["data"]["series"] == {"listed": 1, "linked": 1}
    assert "Dataset failures: 0" in capsys.readouterr().out


def test_datasets_do_not_count_for_the_limit(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.add("1.2.2")
    new.add("1.2.1", LUNG)
    old.add_dataset(LUNG, "a", ["1.2.1"])
    old.add_dataset(LUNG, "b", ["1.2.2"])

    migrate(old, new, limit=1)

    assert set(new.datasets()) == {(LUNG["id"], "a"), (LUNG["id"], "b")}
    out = capsys.readouterr().out
    assert "Series written to: 1" in out and "Datasets migrated or changed: 2" in out


def test_a_dataset_with_a_series_whose_entity_is_outside_the_projects_waits_for_a_run_with_them(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [ADMIN, LUNG])
    old.add("1.2.2", [ADMIN])
    old.add_dataset(ADMIN, "all", ["1.2.1", "1.2.2"])

    migrate(old, new, projects=["admin"])

    assert not new.datasets()
    assert report(capsys.readouterr().out, DEFERRED) == [
        "admin: all, members 1 with entities in a project outside this run's projects"
    ]
    migrate(old, new, projects=["admin", "lung"])
    assert new.contained(new.datasets()[ADMIN["id"], "all"]) == {("1.2.1", LUNG["id"]), ("1.2.2", ADMIN["id"])}


def test_a_failing_dataset_is_listed_and_the_other_datasets_go_on(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.users["carol"] = httpx.Response(500)
    old.add_dataset(LUNG, "a", ["1.2.1"], access_level="private", username="carol")
    old.add_dataset(LUNG, "b", ["1.2.1"], access_level="private")

    with pytest.raises(RuntimeError, match="Migration failed for 0 of 1 series; dataset failures: 1"):
        migrate(old, new)

    assert set(new.datasets()) == {(LUNG["id"], "b (alice)")}
    [failure] = report(capsys.readouterr().out, "Dataset failures")
    assert failure.startswith("lung: a (carol): HTTPStatusError: Server error '500 Internal Server Error'")


def test_a_project_whose_datasets_cannot_be_listed_is_listed_and_the_other_projects_go_on(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    old.datasets[ADMIN["id"]] = httpx.Response(500)
    old.add_dataset(LUNG, "lung-ct", ["1.2.1"])

    with pytest.raises(RuntimeError, match="Migration failed for 0 of 1 series; dataset failures: 1"):
        migrate(old, new)

    assert set(new.datasets()) == {(LUNG["id"], "lung-ct")}
    [failure] = report(capsys.readouterr().out, "Dataset failures")
    assert failure.startswith("admin: the project's datasets: HTTPStatusError: Server error '500 Internal Server")


def test_an_unreachable_service_stops_the_dataset_pass(migrate, capsys):
    old, new = OldStores(), DataApi()
    old.add("1.2.1")
    new.add("1.2.1", LUNG)
    for name in ("a", "b", "c"):
        old.add_dataset(LUNG, name, ["1.2.1"])
    new.fail["create"] = httpx.ConnectError("data-api down")

    with pytest.raises(RuntimeError, match="dataset failures: 1"):
        migrate(old, new)

    out = capsys.readouterr().out
    assert report(out, "Dataset failures") == ["lung: a: ConnectError: data-api down"]
    assert "Datasets not processed, a service is unreachable: 2" in out


def test_the_datasets_of_a_project_outside_the_restriction_are_not_read(migrate):
    old, new = OldStores(), DataApi()
    old.add("1.2.1", [LUNG])
    old.add("1.2.2", [LIVER])
    old.add_dataset(LUNG, "lung-ct", ["1.2.1"])
    old.add_dataset(LIVER, "liver-ct", ["1.2.2"])

    migrate(old, new, projects=["lung"])

    assert old.asked == [("datasets", LUNG["id"]), ("user", "alice")]
    assert set(new.datasets()) == {(LUNG["id"], "lung-ct")}
