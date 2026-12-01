import importlib.util
import json
import sys
import types
from unittest.mock import MagicMock, patch

import airflow  # noqa: F401  # loaded while requests is still real: mock_modules() replaces it
import httpx
import pytest

from .utils import PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
# the plugin package resolves only after the sys.path insert above
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator  # noqa: E402

OPERATOR_PATH = PLUGIN_DIR / "kaapana/operators/LocalDataApiUploadOperator.py"
SERIES_TAG = "0020000E SeriesInstanceUID_keyword"
STUDY_TAG = "0020000D StudyInstanceUID_keyword"
PROJECT_TAG = "00120020 ClinicalTrialProtocolID_keyword"
PROJECT = {"id": "4f1c2a9e-0000-4000-8000-000000000001", "short_id": "4f1c2a9e"}
ADMIN_PROJECT = {"id": "ad000000-0000-4000-8000-000000000001", "short_id": "admin"}
RUN_IDENTIFIER = "workflow-task:service-process-incoming-dcm/run-1/upload-series-to-data-api"
SERIES_FILTER = {"type": "filter", "field": "alternative_identifiers", "op": "contains", "value": "dicom-series:1.2.3"}


class FakeDataClient:
    """Stands in for DataClient and StorageClient; records calls, a call starting with ``fail`` raises ``error``
    (default: HTTP ``status``)."""

    def __init__(self, registered=(), existing=None, fail=None, status=500, error=None):
        self.registered = list(registered)
        self.existing = existing
        self.fail = fail
        request = httpx.Request("POST", "http://data-api/v1")
        self.error = error or httpx.HTTPStatusError(
            "boom", request=request, response=httpx.Response(status, request=request)
        )
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def _record(self, *call):
        self.calls.append(call)
        if self.fail and call[: len(self.fail)] == self.fail:
            raise self.error

    async def list_metadata_keys(self):
        return self.registered

    async def register_metadata_schema(self, key, schema):
        self._record("register", key)

    async def create_entity(self, entity):
        self._record("create", entity)
        return entity

    async def ensure_entity(self, where, entity):
        self._record("ensure", where, entity)
        if entity["metadata"][0]["key"] == "dataset":
            return {"created": True, "entity": {"id": "dataset-" + entity["metadata"][0]["data"]["name"]}}
        if self.existing is not None:
            return {"created": False, "entity": self.existing}
        return {"created": True, "entity": {"id": "series-entity", **entity}}

    async def attach_metadata(self, entity_id, key, data, artifacts=None):
        self._record("attach", entity_id, key)

    async def upload_artifact(self, entity_id, key, artifact_id, content, **kwargs):
        self._record("artifact", entity_id, key, artifact_id)

    async def create_link(self, source_id, target_id, link_type="contains", properties=None):
        self._record("link", source_id, target_id)

    async def register_location(self, entity_id, store, locator):
        self._record("location", entity_id, store, locator)

    def named(self, name):
        return [call for call in self.calls if call[0] == name]

    def series_ensures(self):
        return [call for call in self.named("ensure") if "alternative_identifiers" in call[2]]


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Load the operator with fake data-api/AII, lay out one series, return a starter."""
    dicom_tags = MagicMock(
        series_uid_tag=SERIES_TAG,
        study_uid_tag=STUDY_TAG,
        SOPInstanceUID_tag="00080018 SOPInstanceUID_keyword",
        clinical_trial_protocol_id_tag=PROJECT_TAG,
    )
    monkeypatch.setitem(sys.modules, "data_api", types.SimpleNamespace(DataClient=None, StorageClient=None))
    monkeypatch.setitem(sys.modules, "kaapanapy.helper.HelperOpensearch", types.SimpleNamespace(DicomTags=dicom_tags))
    spec = importlib.util.spec_from_file_location("local_data_api_upload_operator", OPERATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "AIRFLOW_WORKFLOW_DIR", str(tmp_path))
    monkeypatch.setattr(module, "BATCH_NAME", "batch")
    monkeypatch.setattr(module, "ServicesSettings", lambda: types.SimpleNamespace(aii_url="http://aii"), raising=False)
    aii = MagicMock()
    aii.get.return_value.json.return_value = [PROJECT, ADMIN_PROJECT]
    monkeypatch.setattr(module, "requests", aii)

    def add_series(series_uid, study_uid="1.2"):
        element = tmp_path / "run-1" / "batch" / series_uid
        (element / "meta").mkdir(parents=True)
        (element / "meta" / "series.json").write_text(
            json.dumps(
                {
                    SERIES_TAG: series_uid,
                    STUDY_TAG: study_uid,
                    PROJECT_TAG: PROJECT["short_id"],
                    "00120010 ClinicalTrialSponsorName_keyword": "lung",
                }
            )
        )
        (element / "thumb").mkdir()
        (element / "thumb" / "series.png").write_bytes(b"png")
        (element / "val").mkdir()
        (element / "val" / "results-series.json").write_text(json.dumps({"error_count": 0}))
        (element / "val" / "series.html").write_text("<html></html>")

    add_series("1.2.3")

    def start(client, **operator_kwargs):
        with patch.object(KaapanaPythonBaseOperator, "__init__", lambda self, **kwargs: None):
            op = module.LocalDataApiUploadOperator(
                dag=None, metadata_dir="meta", thumbnail_dir="thumb", validation_dir="val", **operator_kwargs
            )
        op.task_id = op.operator_out_dir = "upload-series-to-data-api"

        def construct(name):
            def _construct(*args, **kwargs):
                start.constructed.append((name, kwargs))
                return client

            return _construct

        monkeypatch.setattr(module, "DataClient", construct("data"))
        monkeypatch.setattr(module, "StorageClient", construct("storage"))
        dag_run = types.SimpleNamespace(dag_id="service-process-incoming-dcm", run_id="run-1")
        op.start(ds=None, dag_run=dag_run)

    start.module = module
    start.constructed = []
    start.aii = aii
    start.add_series = add_series
    return start


def test_new_series_is_created_in_one_call_with_identifiers_and_project(run):
    client = FakeDataClient()
    run(client)

    [(_, where, entity)] = client.series_ensures()
    assert entity["alternative_identifiers"] == ["dicom-series:1.2.3", RUN_IDENTIFIER]
    assert {"key": "permissions", "data": {"project": PROJECT["id"], "owner": None}, "artifacts": []} in entity[
        "metadata"
    ]
    project_filter = {"type": "filter", "field": "metadata.permissions.project", "op": "eq", "value": PROJECT["id"]}
    assert where == {"type": "group", "op": "and", "children": [SERIES_FILTER, project_filter]}
    assert not client.named("create") and not [call for call in client.named("attach") if call[2] == "permissions"]
    assert client.named("artifact") and ("link", "dataset-lung", "series-entity") in client.calls
    run.aii.get.assert_called_once_with("http://aii/projects", timeout=30)


def test_the_series_is_registered_as_a_pacs_location_of_its_entity(run):
    client = FakeDataClient()
    run(client)

    assert client.named("location") == [
        ("location", "series-entity", "dcm4chee", {"study_uid": "1.2", "series_uid": "1.2.3"})
    ]


def test_the_pacs_store_is_a_parameter(run):
    client = FakeDataClient()
    run(client, pacs_store="other-pacs")

    [(_, _, store, _)] = client.named("location")
    assert store == "other-pacs"


def test_both_clients_ask_kaapanapy_for_a_token_per_request_and_span_all_projects(run):
    run(FakeDataClient())

    token = run.module.get_project_user_access_token
    assert sorted(name for name, _ in run.constructed) == ["data", "storage"]
    assert all(kwargs == {"access_token": token} for _, kwargs in run.constructed)


def test_series_of_an_unknown_project_is_filed_under_the_admin_project(run):
    run.aii.get.return_value.json.return_value = [ADMIN_PROJECT]
    client = FakeDataClient()
    run(client)

    [(_, where, entity)] = client.series_ensures()
    project_filter = {
        "type": "filter",
        "field": "metadata.permissions.project",
        "op": "eq",
        "value": ADMIN_PROJECT["id"],
    }
    assert where == {"type": "group", "op": "and", "children": [SERIES_FILTER, project_filter]}
    assert {"key": "permissions", "data": {"project": ADMIN_PROJECT["id"], "owner": None}, "artifacts": []} in entity[
        "metadata"
    ]
    dataset_ensures = [call for call in client.named("ensure") if call not in client.series_ensures()]
    assert {call[2]["metadata"][1]["data"]["project"] for call in dataset_ensures} == {ADMIN_PROJECT["id"]}
    assert ("link", "dataset-lung", "series-entity") in client.calls


def test_series_already_in_the_project_is_skipped(run):
    client = FakeDataClient(existing={"id": "other", "alternative_identifiers": ["dicom-series:1.2.3", "other-run"]})
    run(client)

    assert not client.named("artifact") and not client.named("attach") and not client.named("link")
    assert client.named("location") == [("location", "other", "dcm4chee", {"study_uid": "1.2", "series_uid": "1.2.3"})]


def test_a_reingest_repairs_the_location_an_earlier_run_failed_to_register(run):
    first = FakeDataClient(fail=("location",), error=httpx.ConnectError("storage-api down"))
    with pytest.raises(RuntimeError, match="ConnectError"):
        run(first)

    second = FakeDataClient(
        existing={"id": "series-entity", "alternative_identifiers": ["dicom-series:1.2.3", "workflow-task:x/run-0/t"]}
    )
    run(second)

    assert second.named("location") == [
        ("location", "series-entity", "dcm4chee", {"study_uid": "1.2", "series_uid": "1.2.3"})
    ]


def test_retry_completes_the_entity_its_own_run_created(run):
    # The earlier attempt already linked it, so the links answer 409.
    client = FakeDataClient(
        existing={"id": "mine", "alternative_identifiers": ["dicom-series:1.2.3", RUN_IDENTIFIER]},
        fail=("link",),
        status=409,
    )
    run(client)

    assert ("location", "mine", "dcm4chee", {"study_uid": "1.2", "series_uid": "1.2.3"}) in client.calls
    assert ("artifact", "mine", "dicom-series", "thumbnail") in client.calls
    assert ("attach", "mine", "dicom-series-validation") in client.calls
    assert ("link", "dataset-lung", "mine") in client.calls


def test_only_missing_schemas_are_registered(run):
    client = FakeDataClient(registered=["dicom-series", "permissions"])
    run(client)

    assert client.named("register") == [("register", "dicom-series-validation")]


@pytest.mark.parametrize(
    "failing",
    [
        ("ensure",),
        ("location",),
        ("artifact", "series-entity", "dicom-series"),
        ("attach", "series-entity", "dicom-series-validation"),
        ("link", "dataset-lung"),
        ("link", "dataset-DICOM-Uploads"),
    ],
    ids=["ensure", "pacs-location", "thumbnail", "validation", "dataset-link", "uploads-link"],
)
def test_a_data_api_error_on_a_series_fails_the_task(run, failing):
    with pytest.raises(
        RuntimeError, match=r"data-api upload failed for 1 of 1 series: 1\.2\.3: HTTPStatusError: boom$"
    ):
        run(FakeDataClient(fail=failing))


def test_a_bad_input_file_fails_the_series_before_it_is_registered(run, tmp_path):
    (tmp_path / "run-1" / "batch" / "1.2.3" / "thumb" / "other.png").write_bytes(b"png")
    client = FakeDataClient()
    with pytest.raises(RuntimeError, match=r"1\.2\.3: AssertionError: 2 thumbnails"):
        run(client)

    assert not client.series_ensures()


@pytest.mark.parametrize("series_uid, study_uid", [("1.2.3a", "1.2"), ("1.2.4", "1.2 ")], ids=["series", "study"])
def test_a_uid_storage_api_refuses_fails_the_series_before_it_is_registered(run, series_uid, study_uid):
    run.add_series(series_uid, study_uid)
    client = FakeDataClient()
    with pytest.raises(
        RuntimeError, match=rf"failed for 1 of 2 series: {series_uid}: AssertionError: .*not a DICOM UID"
    ):
        run(client)

    [(_, _, entity)] = client.series_ensures()
    assert entity["alternative_identifiers"][0] == "dicom-series:1.2.3"


def test_a_failing_series_does_not_stop_the_rest_of_the_batch(run):
    run.add_series("1.2.4")
    client = FakeDataClient(fail=("artifact",))
    with pytest.raises(RuntimeError, match="failed for 2 of 2 series") as error:
        run(client)

    assert len(client.series_ensures()) == 2
    assert "1.2.3: HTTPStatusError: boom" in str(error.value) and "1.2.4: HTTPStatusError: boom" in str(error.value)
    run.aii.get.assert_called_once()


def test_an_unreachable_data_api_stops_the_batch_at_once(run):
    run.add_series("1.2.4")
    client = FakeDataClient(fail=("ensure",), error=httpx.ConnectError("data-api down"))
    with pytest.raises(RuntimeError, match="failed for 2 of 2 series") as error:
        run(client)

    [(_, _, entity)] = client.series_ensures()
    attempted = entity["alternative_identifiers"][0].removeprefix("dicom-series:")
    [unprocessed] = {"1.2.3", "1.2.4"} - {attempted}
    assert f"{attempted}: ConnectError: data-api down; {unprocessed}: not processed" in str(error.value)


def test_a_data_api_error_before_the_batch_fails_the_task(run):
    with pytest.raises(httpx.HTTPStatusError):
        run(FakeDataClient(fail=("register",)))


def test_an_aii_error_status_fails_the_task(run):
    run.aii.get.return_value.raise_for_status.side_effect = OSError("503 Server Error")
    with pytest.raises(OSError, match="503"):
        run(FakeDataClient())


def test_an_unreachable_aii_fails_the_task(run):
    run.aii.get.side_effect = ConnectionError("aii down")
    with pytest.raises(ConnectionError):
        run(FakeDataClient())


def listed(tmp_path, series_uid="1.2.3"):
    """The entities the upload listed for the series' batch element, None for no list."""
    path = tmp_path / "run-1" / "batch" / series_uid / "upload-series-to-data-api" / "entities.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else None


def test_the_entity_of_a_series_is_listed_for_the_next_operators(run, tmp_path):
    run(FakeDataClient())

    assert listed(tmp_path) == [{"series_uid": "1.2.3", "project": PROJECT["id"], "entity_id": "series-entity"}]


def test_an_entity_another_run_created_is_listed_too(run, tmp_path):
    run(FakeDataClient(existing={"id": "other", "alternative_identifiers": ["dicom-series:1.2.3", "other-run"]}))

    assert listed(tmp_path) == [{"series_uid": "1.2.3", "project": PROJECT["id"], "entity_id": "other"}]


def test_a_series_that_fails_has_no_list_and_the_others_have_theirs(run, tmp_path):
    run.add_series("1.2.4")
    (tmp_path / "run-1" / "batch" / "1.2.3" / "thumb" / "second.png").write_bytes(b"png")
    with pytest.raises(RuntimeError, match=r"failed for 1 of 2 series: 1\.2\.3: AssertionError"):
        run(FakeDataClient())

    assert listed(tmp_path) is None
    assert listed(tmp_path, "1.2.4") == [
        {"series_uid": "1.2.4", "project": PROJECT["id"], "entity_id": "series-entity"}
    ]


def test_a_series_is_listed_only_once_it_is_done(run, tmp_path):
    with pytest.raises(RuntimeError, match="HTTPStatusError"):
        run(FakeDataClient(fail=("link",)))

    assert listed(tmp_path) is None


def test_a_series_without_its_uids_is_skipped_without_a_list(run, tmp_path):
    (tmp_path / "run-1" / "batch" / "1.2.3" / "meta" / "series.json").write_text(json.dumps({STUDY_TAG: "1.2"}))
    run(FakeDataClient())

    assert listed(tmp_path) is None
