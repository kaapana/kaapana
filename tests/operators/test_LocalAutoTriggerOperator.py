import json
import sys
from glob import glob as real_glob
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from airflow.exceptions import AirflowException, DagNotFound, DagRunAlreadyExists
from attr import dataclass

from .generator import generate_ct
from .utils import PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator

PROJECT = {"id": "6f1c2a3b-0000-4000-8000-000000000000", "name": "MyProject"}
ADMIN = {"id": "00000000-0000-4000-8000-000000000000", "name": "admin"}


def _aii_get(url):
    # AII resolves the raw tag value; anything else (e.g. lower-cased) is a 404
    known = {"MyProject": PROJECT, "admin": ADMIN}.get(url.rsplit("/", 1)[-1])
    response = MagicMock(ok=known is not None)
    response.json.return_value = known
    return response


@dataclass
class Dag:
    run_id: str
    conf: dict


def test_triggered_conf_carries_project_of_incoming_series(tmp_path):
    rule = tmp_path / "trigger_rule.json"
    rule.write_text(json.dumps([{"search_tags": {}, "dag_ids": {"my-dag": {}}}]))
    generate_ct(
        tmp_path / "run" / "batch" / "series" / "get-input-data" / "ct.dcm",
        {"ClinicalTrialProtocolID": "MyProject"},
    )

    with patch.object(KaapanaPythonBaseOperator, "__init__", lambda *a, **k: None):
        from kaapana.operators import LocalAutoTriggerOperator as module

        op = module.LocalAutoTriggerOperator(dag="")
    op.airflow_workflow_dir = str(tmp_path)
    op.operator_in_dir = "get-input-data"

    def fake_glob(pattern, **kwargs):
        if pattern.endswith("trigger_rule.json"):
            return [str(rule)]
        return real_glob(pattern, **kwargs)

    with patch.object(module, "trigger") as trigger, patch.object(
        module, "requests"
    ) as requests, patch.object(module, "glob", fake_glob):
        requests.get.side_effect = _aii_get
        op.start(ds=None, dag_run=Dag(run_id="run", conf={}))

    assert trigger.call_args.kwargs["dag_id"] == "my-dag"
    assert trigger.call_args.kwargs["conf"]["project_form"] == PROJECT


IMPORT_RUN = "service-process-incoming-dcm-261216101112000042"
OTHER = {"id": "0c9d8e7f-0000-4000-8000-000000000000", "name": "Other"}


class Platform:
    """Airflow's runs and the projects of one test."""

    def __init__(self, tmp_path, module):
        self.tmp_path = tmp_path
        self.module = module
        self.runs = []  # (dag_id, run_id, conf)
        self.unknown_dags = set()
        self.allowed = {
            project["id"]: ["my-dag", "other-dag"]
            for project in (PROJECT, ADMIN, OTHER)
        }
        self.requests = []
        self.before_trigger = lambda dag_id, run_id: None

    def rule(self, name="my", **entry):
        entry = {"search_tags": {}, "dag_ids": {"my-dag": {}}, **entry}
        self.rule_file(name).write_text(json.dumps([entry]))

    def rule_file(self, name):
        return self.tmp_path / f"{name}_trigger_rule.json"

    def series(self, name, project="MyProject", run=IMPORT_RUN, **metadata):
        """An imported series: the project is only in the metadata any more."""
        folder = self.tmp_path / run / "batch" / name
        generate_ct(
            folder / "get-input-data" / "ct.dcm", {"SeriesInstanceUID": f"1.2.{name}"}
        )
        (folder / "dcm2json").mkdir()
        (folder / "dcm2json" / f"{name}.json").write_text(
            json.dumps(
                {"00120020 ClinicalTrialProtocolID_keyword": project, **metadata}
            )
        )

    def get(self, url, timeout=None):
        self.requests.append(url)
        if url.endswith("/software-mappings"):
            response = MagicMock(ok=True, status_code=200)
            response.json.return_value = [
                {"software_uuid": dag_id} for dag_id in self.allowed[url.split("/")[-2]]
            ]
            return response
        known = {"MyProject": PROJECT, "admin": ADMIN, "Other": OTHER}.get(
            url.rsplit("/", 1)[-1]
        )
        response = MagicMock(ok=known is not None, status_code=200 if known else 404)
        response.json.return_value = known
        return response

    def trigger(self, dag_id, run_id, conf, replace_microseconds):
        self.before_trigger(dag_id, run_id)
        if dag_id in self.unknown_dags:
            raise DagNotFound(f"Dag id {dag_id} not found in DagModel")
        if self.find(dag_id, run_id):
            raise DagRunAlreadyExists(
                dag_run=SimpleNamespace(dag_id=dag_id, run_id=run_id),
                execution_date=None,
                run_id=run_id,
            )
        self.runs.append((dag_id, run_id, json.loads(json.dumps(conf))))

    def find(self, dag_id, run_id):
        return [
            SimpleNamespace(conf=conf)
            for known_dag, known_run, conf in self.runs
            if (known_dag, known_run) == (dag_id, run_id)
        ]

    def start(self, after_import=True, run=IMPORT_RUN):
        with patch.object(
            KaapanaPythonBaseOperator, "__init__", lambda *a, **k: None
        ):
            op = self.module.LocalAutoTriggerOperator(
                dag="",
                after_import=after_import,
                metadata_operator=SimpleNamespace(operator_out_dir="dcm2json"),
            )
        op.airflow_workflow_dir = str(self.tmp_path)
        op.operator_in_dir = "get-input-data"
        op.start(ds=None, dag_run=Dag(run_id=run, conf={}))

    def started(self):
        """(dag id, project, series) of every run."""
        return sorted(
            (dag_id, conf["project_form"]["name"], conf["data_form"]["identifiers"])
            for dag_id, _, conf in self.runs
        )


@pytest.fixture
def platform(tmp_path):
    from kaapana.operators import LocalAutoTriggerOperator as module

    platform = Platform(tmp_path, module)

    def fake_glob(pattern, **kwargs):
        if pattern.endswith("trigger_rule.json"):
            return [str(path) for path in tmp_path.glob("*trigger_rule.json")]
        return real_glob(pattern, **kwargs)

    with patch.object(module, "trigger", platform.trigger), patch.object(
        module, "DagRun", SimpleNamespace(find=platform.find)
    ), patch.object(module, "requests") as requests, patch.object(
        module, "glob", fake_glob
    ), patch.object(
        module.time, "sleep"
    ):
        requests.get.side_effect = platform.get
        yield platform


SINGLE = {"my-dag": {"single_execution": True, "workflow_form": {"model": "a"}}}


def test_each_stage_triggers_only_its_own_rules(platform):
    platform.rule("arrival", dag_ids={"other-dag": {}})
    platform.rule("imported", dag_ids=SINGLE, after_import=True)
    platform.series("1")

    with patch.object(platform.module, "generate_run_id", lambda dag: f"{dag}-1"):
        platform.start(after_import=False)
    assert [dag_id for dag_id, _, _ in platform.runs] == ["other-dag"]

    platform.runs.clear()
    platform.start()
    assert platform.started() == [("my-dag", "MyProject", ["1.2.1"])]
    conf = platform.runs[0][2]
    assert conf["project_form"] == PROJECT
    assert conf["workflow_form"] == {"model": "a", "username": "system"}


def test_rule_at_arrival_needs_no_permission(platform):
    platform.rule(dag_ids={"unassigned-dag": {}})
    platform.series("1")
    with patch.object(platform.module, "generate_run_id", lambda dag: f"{dag}-1"):
        platform.start(after_import=False)
    assert [dag_id for dag_id, _, _ in platform.runs] == ["unassigned-dag"]


def test_series_of_one_batch_keep_their_own_project_and_identifiers(platform):
    platform.rule("single", dag_ids=SINGLE, after_import=True)
    platform.rule("batch", dag_ids={"other-dag": {}}, after_import=True)
    platform.series("1")
    platform.series("2", project="Other")
    platform.series("3", project=["MyProject"])
    platform.start()
    assert platform.started() == [
        ("my-dag", "MyProject", ["1.2.1"]),
        ("my-dag", "MyProject", ["1.2.3"]),
        ("my-dag", "Other", ["1.2.2"]),
        ("other-dag", "MyProject", ["1.2.1", "1.2.3"]),
        ("other-dag", "Other", ["1.2.2"]),
    ]
    # one lookup of the permissions per project
    mappings = [url for url in platform.requests if url.endswith("/software-mappings")]
    assert len(mappings) == len(set(mappings)) == 2


def test_projects_limit_a_rule_and_an_unknown_project_is_the_admin_project(platform):
    platform.rule("mine", dag_ids=SINGLE, after_import=True, projects=[PROJECT["id"]])
    platform.rule(
        "admin", dag_ids={"other-dag": {}}, after_import=True, projects=[ADMIN["id"]]
    )
    platform.rule("nobody", dag_ids=SINGLE, after_import=True, projects=[])
    platform.series("1")
    platform.series("2", project="Other")
    platform.series("3", project="gone")
    platform.start()
    assert platform.started() == [
        ("my-dag", "MyProject", ["1.2.1"]),
        ("other-dag", "admin", ["1.2.3"]),
    ]


def test_projects_limit_a_rule_at_arrival_too(platform):
    """A rule that names projects never starts for the data of another one."""
    platform.rule("mine", dag_ids={"my-dag": {}}, projects=[PROJECT["id"]])
    platform.rule("admins", dag_ids={"other-dag": {}}, projects=[ADMIN["id"]])
    generate_ct(
        platform.tmp_path / IMPORT_RUN / "batch" / "1" / "get-input-data" / "ct.dcm",
        {"ClinicalTrialProtocolID": "MyProject"},
    )
    with patch.object(platform.module, "generate_run_id", lambda dag: f"{dag}-1"):
        platform.start(after_import=False)
    assert [dag_id for dag_id, _, _ in platform.runs] == ["my-dag"]


def test_archived_project_starts_nothing(platform):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    with patch.dict(PROJECT, {"is_archived": True}):
        platform.start()
    assert platform.runs == []


def test_search_tags_are_checked_after_the_import(platform):
    modality = "0x0008,0x0060"
    platform.rule("mr", dag_ids=SINGLE, after_import=True, search_tags={modality: "MR"})
    platform.series("1")
    platform.start()
    assert platform.runs == []
    platform.rule(
        "ct", dag_ids=SINGLE, after_import=True, search_tags={modality: "MR,CT"}
    )
    platform.start()
    assert len(platform.runs) == 1


def test_project_without_permission_starts_nothing(platform):
    platform.allowed[PROJECT["id"]] = ["other-dag"]
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    platform.series("2", project="Other")
    platform.start()
    assert platform.started() == [("my-dag", "Other", ["1.2.2"])]


@pytest.mark.parametrize(
    "metadata",
    [
        {"project": "dicom-test"},
        {
            "project": "admin",
            "RequestedClinicalTrialProtocolID_keyword": "Phantom-Example",
        },
    ],
)
def test_test_data_starts_nothing(platform, metadata):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1", **metadata)
    platform.start()
    assert platform.runs == []


def test_missing_workflow_is_skipped(platform):
    platform.unknown_dags = {"my-dag"}
    platform.rule("a", dag_ids=SINGLE, after_import=True)
    platform.rule("b", dag_ids={"other-dag": {}}, after_import=True)
    platform.series("1")
    platform.start()
    assert platform.started() == [("other-dag", "MyProject", ["1.2.1"])]


def test_failures_are_raised_after_all_rules_were_tried(platform):
    platform.rule_file("a").write_text("{ not json")
    platform.rule("b", dag_ids={"other-dag": None}, after_import=True)
    platform.rule("c", dag_ids=SINGLE, after_import=True)
    platform.series("1")
    with pytest.raises(AirflowException) as failed:
        platform.start()
    assert "a_trigger_rule.json" in str(failed.value)
    assert "b_trigger_rule.json" in str(failed.value)
    assert platform.started() == [("my-dag", "MyProject", ["1.2.1"])]


def test_unavailable_project_service_is_no_unknown_project(platform):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    unavailable = MagicMock(ok=False, status_code=503)
    unavailable.raise_for_status.side_effect = RuntimeError("503")
    with patch.object(platform, "get", lambda url, timeout=None: unavailable):
        platform.module.requests.get.side_effect = platform.get
        with pytest.raises(AirflowException):
            platform.start()
    assert platform.runs == []


def test_retry_triggers_nothing_twice(platform):
    platform.rule("a", dag_ids=SINGLE, after_import=True)
    other = {"other-dag": {"single_execution": True}}
    platform.rule("b", dag_ids=other, after_import=True)
    platform.series("1")
    platform.series("2")

    def fail_once(dag_id, run_id):
        if dag_id == "other-dag":
            platform.before_trigger = lambda dag_id, run_id: None
            raise RuntimeError("database gone")

    platform.before_trigger = fail_once
    with pytest.raises(AirflowException):
        platform.start()
    assert len(platform.runs) == 3
    platform.start()
    assert platform.started() == [
        ("my-dag", "MyProject", ["1.2.1"]),
        ("my-dag", "MyProject", ["1.2.2"]),
        ("other-dag", "MyProject", ["1.2.1"]),
        ("other-dag", "MyProject", ["1.2.2"]),
    ]
    # a new import of the same series is a new start
    platform.series("1", run="service-process-incoming-dcm-261217101112000042")
    platform.start(run="service-process-incoming-dcm-261217101112000042")
    assert len(platform.runs) == 6


def test_run_ids_keep_the_format_other_components_parse(platform):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    platform.start()
    ((_, run_id, _),) = platform.runs
    assert run_id.startswith("my-dag-261216101112")
    assert len(run_id) == len("my-dag-") + 18
    assert run_id.rsplit("-", 1)[1].isdigit()


def test_collision_with_another_run_is_no_earlier_start(platform):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    platform.start()
    (own,) = platform.runs
    # the same run id, taken by the run of another series
    platform.runs[:] = [(own[0], own[1], {**own[2], "auto_trigger_key": "other"})]
    platform.start()
    assert len(platform.runs) == 2
    # the retry finds the run behind the taken id
    platform.start()
    assert len(platform.runs) == 2


def test_taken_execution_date_is_tried_again_with_the_same_run_id(platform):
    platform.rule(dag_ids=SINGLE, after_import=True)
    platform.series("1")
    tried = []

    def collide_once(dag_id, run_id):
        tried.append(run_id)
        if len(tried) == 1:
            raise DagRunAlreadyExists(
                dag_run=SimpleNamespace(dag_id=dag_id, run_id="another"),
                execution_date=None,
                run_id=run_id,
            )

    platform.before_trigger = collide_once
    platform.start()
    assert len(platform.runs) == 1
    assert tried[0] == tried[1]
