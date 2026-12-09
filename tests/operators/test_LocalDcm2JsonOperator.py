import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from attr import dataclass

from .generator import (
    MINUS_DATETIME,
    NOW,
    PLUS_DATETIME,
    generate_ct,
    generate_rtstruct,
    generate_seg,
)
from .utils import DICOM_TAG_DICT, PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator


def __init__(self, *args, **kwargs):
    pass


@dataclass
class Dag:
    run_id: str
    conf: dict


AIRFLOW_WORKFLOW_DIR = "tests/airflow_workflow_dir"
OPERATOR_IN_DIR = "operator_in_dir"
OPERATOR_OUT_DIR = "operator_out_dir"
BATCH_NAME = "batch_name"
DAG_RUN_ID = "dag_run_id"
RUN_DIR = Path(AIRFLOW_WORKFLOW_DIR) / DAG_RUN_ID


@pytest.fixture
def op(request):
    # Default parameters
    marker = request.node.get_closest_marker("params")
    if marker is None:
        params = {}
    else:
        params = marker.args[0]

    os.environ["DICT_PATH"] = str(DICOM_TAG_DICT)

    dag = Dag(run_id=DAG_RUN_ID, conf={})

    def mock_decorator_function(func):
        def wrapper(*args, **kwargs):
            result = func(dag_run=dag, *args, **kwargs)
            return result

        return wrapper

    mock1 = patch.object(KaapanaPythonBaseOperator, "__init__", __init__)
    mock4 = patch(
        "kaapana.operators.HelperCaching.cache_operator_output",
        mock_decorator_function,
    )
    # with mock1, mock2, mock3, mock4:
    with mock1, mock4:
        from kaapana.operators.LocalDcm2JsonOperator import LocalDcm2JsonOperator

        op = LocalDcm2JsonOperator(dag="", exit_on_error=True)
        op.airflow_workflow_dir = AIRFLOW_WORKFLOW_DIR
        op.operator_in_dir = OPERATOR_IN_DIR
        op.operator_out_dir = OPERATOR_OUT_DIR
        op.batch_name = BATCH_NAME

        op.manage_cache = "ignore"

        ct_path = RUN_DIR / BATCH_NAME / "ct" / OPERATOR_IN_DIR / "ct.dcm"
        seg_path = RUN_DIR / BATCH_NAME / "seg" / OPERATOR_IN_DIR / "seg.dcm"
        rtst_path = RUN_DIR / BATCH_NAME / "rtst" / OPERATOR_IN_DIR / "rtst.dcm"

        generate_ct(ct_path, params)
        generate_seg(seg_path, params)
        generate_rtstruct(rtst_path, params)

        return op


@pytest.mark.parametrize(
    "sponsor, protocol, dataset, project",
    [
        # Data from a PACS is grouped by the study shortcode it addresses.
        (None, "STUDY1", "STUDY1", "abc123"),
        (None, "UNKNOWN", "UNKNOWN", "admin"),
        # An upload's dataset name replaces the shortcode; the project stays.
        ("kp-mydata", "STUDY1", "mydata", "abc123"),
        ("kp-mydata", None, "mydata", "admin"),
    ],
)
def test_upload_dataset_name_replaces_shortcode(op, sponsor, protocol, dataset, project):
    op._projects = [{"short_id": "abc123", "external_id": "STUDY1", "name": "study"}]
    metadata = {}
    if sponsor:
        metadata["00120010 ClinicalTrialSponsorName_keyword"] = sponsor
    if protocol:
        metadata["00120020 ClinicalTrialProtocolID_keyword"] = protocol
    result = op._sanitize_project_and_dataset(metadata)
    assert result["RequestedClinicalTrialProtocolID_keyword"] == dataset
    assert result["00120020 ClinicalTrialProtocolID_keyword"] == project


SHARED_SHORTCODE_PROJECTS = [
    {"id": "uuid-admin", "short_id": "admin", "name": "admin"},
    {"id": "uuid-a", "short_id": "aaa111", "external_id": "S&1", "name": "study-a"},
    {"id": "uuid-b", "short_id": "bbb222", "external_id": "S&1", "name": "study-b"},
]
MODULE = "kaapana.operators.LocalDcm2JsonOperator"


class FakeVariables:
    def __init__(self):
        self.values = {}

    def get(self, key, default_var=None):
        return self.values.get(key, default_var)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)


def new_run(op):
    """State a fresh task run starts with."""
    op._projects = SHARED_SHORTCODE_PROJECTS
    op._notified_external_ids = set()


def route(op, protocol="S&1"):
    metadata = {"00120020 ClinicalTrialProtocolID_keyword": protocol}
    return op._sanitize_project_and_dataset(metadata)


def test_shared_shortcode_goes_to_admin_and_notifies_once_a_day(op):
    variables = FakeVariables()
    with patch(f"{MODULE}.Variable", variables), patch(f"{MODULE}.requests") as requests:
        new_run(op)
        result = route(op)
        assert result["00120020 ClinicalTrialProtocolID_keyword"] == "admin"
        assert result["RequestedClinicalTrialProtocolID_keyword"] == "S&1"
        assert requests.post.call_count == 1
        url = requests.post.call_args.args[0]
        body = requests.post.call_args.kwargs["json"]
        assert url.endswith("/v2/uuid-admin")
        assert requests.post.call_args.kwargs["timeout"]
        # The bell shows the title as text and the description as HTML.
        assert body["title"] == "External ID 'S&1' matches 2 projects"
        assert "'S&amp;1'" in body["description"]
        assert "'study-a', 'study-b'" in body["description"]

        # A second series of the same run, and a later run the same day, send nothing.
        route(op)
        new_run(op)
        route(op)
        assert requests.post.call_count == 1

        # On the next day it is sent again.
        (key,) = variables.values
        variables.values[key] = "2000-01-01"
        new_run(op)
        route(op)
        assert requests.post.call_count == 2


def test_failed_notification_keeps_routing_and_is_retried(op):
    variables = FakeVariables()
    with patch(f"{MODULE}.Variable", variables), patch(f"{MODULE}.requests") as requests:
        requests.post.side_effect = RuntimeError("notification-service down")
        new_run(op)
        result = route(op)
        assert result["00120020 ClinicalTrialProtocolID_keyword"] == "admin"
        assert variables.values == {}

        requests.post.side_effect = None
        new_run(op)
        route(op)
        assert requests.post.call_count == 2


def test_shared_shortcode_in_a_project_run_goes_to_that_project(op):
    with patch(f"{MODULE}.Variable", FakeVariables()), patch(f"{MODULE}.requests"):
        new_run(op)
        metadata = {"00120020 ClinicalTrialProtocolID_keyword": "S&1"}
        result = op._sanitize_project_and_dataset(
            metadata, default_project_short_id="ccc333"
        )
    assert result["00120020 ClinicalTrialProtocolID_keyword"] == "ccc333"


def test_archived_duplicate_does_not_count(op):
    op._projects = [
        {**SHARED_SHORTCODE_PROJECTS[1], "is_archived": True},
        SHARED_SHORTCODE_PROJECTS[2],
    ]
    op._notified_external_ids = set()
    metadata = {"00120020 ClinicalTrialProtocolID_keyword": "S&1"}
    result = op._sanitize_project_and_dataset(metadata)
    assert result["00120020 ClinicalTrialProtocolID_keyword"] == "bbb222"


def read_ct():
    ct_path = RUN_DIR / BATCH_NAME / "ct" / OPERATOR_OUT_DIR / "ct.json"
    with open(ct_path, "r") as fp:
        return json.load(fp)


def read_seg():
    seg_path = RUN_DIR / BATCH_NAME / "seg" / OPERATOR_OUT_DIR / "seg.json"
    with open(seg_path, "r") as fp:
        return json.load(fp)


def read_rtst():
    rtst_path = RUN_DIR / BATCH_NAME / "rtst" / OPERATOR_OUT_DIR / "rtst.json"
    with open(rtst_path, "r") as fp:
        return json.load(fp)


# Standard CT
def test_standard_ct(op):
    op.start()
    json_ct = read_ct()

    assert (
        json_ct["00100010 PatientName_keyword_alphabetic"]
        == 'SAIC_Pfenning_Prop++luss"2"^1.Messung'
    )


# PatientAge
@pytest.mark.params(
    {
        "PatientAge": "004Y",
        "PatientBirthDate": "",
    },
)
def test_patient_age(op):
    op.start()
    json_ct = read_ct()
    # timestamp = json_ct["0008002A AcquisitionDateTime_datetime"]
    # patient_birthdate = json_ct["00100030 PatientBirthDate_date"]
    derived_age = json_ct["00000000 DerivedPatientAge_integer"]

    assert derived_age == 4


# DATETIMES
@pytest.mark.params(
    {"AcquisitionDateTime": NOW.strftime("%Y%m%d%H")},
)
def test_unparsable_datetime(op):
    with pytest.raises(ValueError):
        op.start()


@pytest.mark.params(
    {"AcquisitionDateTime": MINUS_DATETIME.strftime("%Y%m%d%H%M%S.%f%z")},
)
def test_minus_timezone_datetime(op):
    with pytest.raises(ValueError):
        op.start()


@pytest.mark.params(
    {"AcquisitionDateTime": PLUS_DATETIME.strftime("%Y%m%d%H%M%S.%f%z")},
)
def test_plus_timezone_datetime(op):
    with pytest.raises(ValueError):
        op.start()


# Bulk mode with several series in one batch element, one subfolder each
def test_bulk_writes_one_json_per_series_folder(op, tmp_path):
    op.bulk = True
    op.airflow_workflow_dir = str(tmp_path)
    element_dir = tmp_path / DAG_RUN_ID / BATCH_NAME / "ref"
    generate_ct(element_dir / OPERATOR_IN_DIR / "series-a" / "ct.dcm", {})
    generate_ct(element_dir / OPERATOR_IN_DIR / "series-b" / "ct.dcm", {})
    op.start()

    out_files = (element_dir / OPERATOR_OUT_DIR).glob("*.json")
    assert sorted(f.name for f in out_files) == ["series-a.json", "series-b.json"]


@pytest.mark.parametrize(
    "input_age, expected_output",
    [
        ("0100Y", 100),
        ("0034Y", 34),
        ("0015Y", 15),
        ("0000Y", 0),
        ("0001M", 0),
        ("0006W", 0),
        ("0366D", 1),
    ],
)
def test_process_age_string(input_age, expected_output):
    from kaapana.operators.LocalDcm2JsonOperator import process_age_string

    age = process_age_string(input_age)
    assert age == expected_output


@pytest.mark.parametrize(
    "vr, value_str, expected_value, expected_type",
    [
        # Keyword
        ("AE", "value", "value", "keyword"),
        ("AE", "value", "value", "keyword"),
        ("AS", "value", "value", "keyword"),
        ("AT", "value", "value", "keyword"),
        ("CS", "value", "value", "keyword"),
        ("LO", "value", "value", "keyword"),
        ("LT", "value", "value", "keyword"),
        ("OB", "value", "value", "keyword"),
        ("OW", "value", "value", "keyword"),
        ("SH", "value", "value", "keyword"),
        ("ST", "value", "value", "keyword"),
        ("UC", "value", "value", "keyword"),
        ("UI", "value", "value", "keyword"),
        ("UN", "value", "value", "keyword"),
        ("UT", "value", "value", "keyword"),
        # DCM_DATETIME_FORMAT = "%Y%m%d%H%M%S.%f"
        # KAAPANA_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
        (
            "DT",
            "20240101120000",
            # From UTC to Berlin
            "2024-01-01 11:00:00.000000",
            "datetime",
        ),
        (
            "DT",
            "20240101",
            "2024-01-01 00:00:00.000000",
            "datetime",
        ),
        # DCM_TIME_FORMAT = "%H%M%S.%f"
        # KAAPANA_TIME_FORMAT = "%H:%M:%S.%f"
        (
            "TM",
            "120000",
            # Not from UTC to Berlin
            "12:00:00.000000",
            "time",
        ),
        (
            "TM",
            "000000",
            "00:00:00.000000",
            "time",
        ),
        # DCM_DATE_FORMAT = "%Y%m%d"
        # KAAPANA_DATE_FORMAT = "%Y-%m-%d"
        (
            "DA",
            "20240505",
            "2024-05-05",
            "date",
        ),
        (
            "DA",
            "20240101",
            "2024-01-01",
            "date",
        ),
        # Float
        ("DS", 0.001, 0.001, "float"),
        ("FL", 0.001, 0.001, "float"),
        ("FD", 2, 2.0, "float"),
        ("OD", "0.001", 0.001, "float"),
        ("OF", 0.001, 0.001, "float"),
        # Int
        ("IS", 0, 0, "integer"),
        ("SL", "1", 1, "integer"),
        ("SS", "0.5", 0, "integer"),
        ("UL", "0.sd5", "0.sd5", "integer"),
        ("US", 0.001, 0, "integer"),
    ],
)
def test_normalize_tag(op, vr, value_str, expected_value, expected_type):
    new_tag = "00000000 TestTag"
    metadata = op._normalize_tag(new_tag, vr, value_str, {})
    if expected_type is None:
        assert f"{new_tag}_{expected_type}" not in metadata.keys()

    assert metadata[f"{new_tag}_{expected_type}"] == expected_value

    if expected_type == "keyword":
        isinstance(metadata[f"{new_tag}_{expected_type}"], str)
    elif expected_type == "datetime":
        isinstance(metadata[f"{new_tag}_{expected_type}"], str)
    elif expected_type == "date":
        isinstance(metadata[f"{new_tag}_{expected_type}"], str)
    elif expected_type == "time":
        isinstance(metadata[f"{new_tag}_{expected_type}"], str)
    elif expected_type == "float":
        isinstance(metadata[f"{new_tag}_{expected_type}"], float)
    elif expected_type == "integer":
        isinstance(metadata[f"{new_tag}_{expected_type}"], int)


@pytest.mark.parametrize(
    "vr, value_str, expected_value, expected_type",
    [
        # Person Name
        (
            "PN",
            {"Alphabetic": "My\\{Int\\}io+n-12345678900-==][]' @!@##$%^&*()_"},
            "My\\{Int\\}io+n-12345678900-==][]' @!@##$%^&*()_",
            "keyword_alphabetic",
        ),
        (
            "PN",
            {"Ideographic": "FamilyName"},
            "FamilyName",
            "keyword_ideographic",
        ),
        (
            "PN",
            {"Phonetic": "FamilyName"},
            "FamilyName",
            "keyword_phonetic",
        ),
    ],
)
def test_normalize_tag_personname(op, vr, value_str, expected_value, expected_type):
    new_tag = "00000000 TestTag"
    metadata = op._normalize_tag(new_tag, vr, value_str, {})
    assert metadata[f"{new_tag}_{expected_type}"] == expected_value


@pytest.mark.params({"TagAngleFirstAxis": 7.23e75, "SliceThickness": "0.625"})
def test_unstorable_numbers_are_skipped(op):
    # An OpenSearch float field cannot hold 7.23e+75 and pydicom cannot read
    # "0,625": both tags are left out and the rest of the series is extracted.
    ct_path = RUN_DIR / BATCH_NAME / "ct" / OPERATOR_IN_DIR / "ct.dcm"
    ct_path.write_bytes(ct_path.read_bytes().replace(b"0.625 ", b"0,625 "))
    op.start()
    json_ct = read_ct()
    assert "00189019 TagAngleFirstAxis_float" not in json_ct
    assert "00180050 SliceThickness_float" not in json_ct


# @pytest.mark.parametrize(
#     "vr, value_str, expected_value, expected_type",
#     [
#         # Sequence
#         ("SQ", [], [], "object"),
#     ],
# )
# def test_normalize_tag_sequence(
#     op, vr, value_str, expected_value, expected_type
# ):
#     new_tag = "00000000 TestTag"
#     metadata = op._normalize_tag(new_tag, vr, value_str, {})
#     assert metadata[f"{new_tag}_{expected_type}"] == expected_value
