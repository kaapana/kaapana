import importlib.util
import json
import sys
import types
from unittest.mock import patch

import airflow  # noqa: F401  # loaded while requests is still real: mock_modules() replaces it
import httpx
import pytest
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian

from .utils import PLUGIN_DIR, mock_modules

sys.path.insert(0, str(PLUGIN_DIR))
mock_modules()
# the plugin package resolves only after the sys.path insert above
from kaapana.operators.KaapanaPythonBaseOperator import KaapanaPythonBaseOperator  # noqa: E402

OPERATOR_PATH = PLUGIN_DIR / "kaapana/operators/LocalDataApiDicomwebEntryOperator.py"
LUNG = {"id": "10000000-0000-4000-8000-000000000001", "short_id": "lung"}
LIVER = {"id": "20000000-0000-4000-8000-000000000001", "short_id": "liver"}
STUDY, SERIES = "1.2.826.0.1.7", "1.2.826.0.1.7.1"
_STRING, _INTEGER = {"type": "string"}, {"type": "integer"}
# What the operator registers for its default attributes; dicomweb-api's tests hold the same schema, as its search
# reads it.
DEFAULT_SCHEMA = {
    "type": "object",
    "properties": {
        "StudyInstanceUID": {**_STRING, "x-level": "study"},
        "StudyDate": {**_STRING, "x-level": "study"},
        "StudyTime": {**_STRING, "x-level": "study"},
        "AccessionNumber": {**_STRING, "x-level": "study"},
        "StudyDescription": {**_STRING, "x-level": "study"},
        "StudyID": {**_STRING, "x-level": "study"},
        "ReferringPhysicianName": {**_STRING, "x-level": "study"},
        "PatientName": {**_STRING, "x-level": "study"},
        "PatientID": {**_STRING, "x-level": "study"},
        "PatientBirthDate": {**_STRING, "x-level": "study"},
        "PatientSex": {**_STRING, "x-level": "study"},
        "SeriesInstanceUID": {**_STRING, "x-level": "series"},
        "Modality": {**_STRING, "x-level": "series"},
        "SeriesNumber": {**_INTEGER, "x-level": "series"},
        "SeriesDescription": {**_STRING, "x-level": "series"},
        "SeriesDate": {**_STRING, "x-level": "series"},
        "SeriesTime": {**_STRING, "x-level": "series"},
        "NumberOfSeriesRelatedInstances": {**_INTEGER, "x-level": "series"},
    },
    "required": ["StudyInstanceUID", "SeriesInstanceUID", "Modality", "NumberOfSeriesRelatedInstances"],
    "additionalProperties": False,
}
# Every test instance's header, without AccessionNumber's value, ReferringPhysicianName and SeriesTime.
HEADER = {
    "ImageType": ["ORIGINAL", "PRIMARY", "AXIAL"],
    "StudyDate": "20240131",
    "SeriesDate": "20240131",
    "StudyTime": "101530.250",
    "AccessionNumber": "",
    "Modality": "CT",
    "ModalitiesInStudy": "CT",
    "StudyDescription": "CT THORAX",
    "SeriesDescription": "Lung 1.0",
    "PatientName": "Doe^Jane==Dough^Jayne",
    "PatientID": "P-001",
    "PatientBirthDate": "19700101",
    "PatientSex": "F",
    "StudyInstanceUID": STUDY,
    "SeriesInstanceUID": SERIES,
    "StudyID": "S1",
    "SeriesNumber": 3,
    "NumberOfSeriesRelatedInstances": 999,
    "PixelSpacing": [0.7, 0.75],
}
DEFAULT_ENTRY = {
    "StudyInstanceUID": STUDY,
    "StudyDate": "20240131",
    "StudyTime": "101530.250",
    "StudyDescription": "CT THORAX",
    "StudyID": "S1",
    "PatientName": "Doe^Jane",
    "PatientID": "P-001",
    "PatientBirthDate": "19700101",
    "PatientSex": "F",
    "SeriesInstanceUID": SERIES,
    "Modality": "CT",
    "SeriesNumber": 3,
    "SeriesDescription": "Lung 1.0",
    "SeriesDate": "20240131",
    "NumberOfSeriesRelatedInstances": 2,
}


def write(path, sop_uid, number=None, **attributes):
    """A CT instance with HEADER's attributes, ``attributes`` changing them; None leaves one out."""
    dataset = Dataset()
    dataset.file_meta = FileMetaDataset()
    dataset.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset.file_meta.MediaStorageSOPClassUID = CTImageStorage
    dataset.file_meta.MediaStorageSOPInstanceUID = sop_uid
    values = {**HEADER, "SOPClassUID": CTImageStorage, "SOPInstanceUID": sop_uid, "InstanceNumber": number}
    for keyword, value in {**values, **attributes}.items():
        if value is not None:
            setattr(dataset, keyword, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    dataset.save_as(path, write_like_original=False)


class FakeDataApi:
    """data-api's schema of the entry and the entities, as DataClient answers: ``entities`` maps an entity id to its
    series. An attach to an unknown entity is its 404, ``refuse`` a detail that refuses every entry with a 400. A call
    whose name is in ``fail`` raises the error given there."""

    def __init__(self, entities=None, schema=None):
        self.entities = {"e-1": SERIES} if entities is None else entities
        self.schema = schema
        self.refuse = None
        self.entries = {}
        self.calls = []
        self.fail = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def _record(self, *call):
        self.calls.append(call)
        if call[0] in self.fail:
            raise self.fail[call[0]]

    async def get_metadata_schema(self, key):
        self._record("get-schema", key)
        return self.schema

    async def register_metadata_schema(self, key, schema):
        self._record("register", key)
        self.schema = schema

    async def query_index(self, where):
        self._record("query", where)
        uid = where["children"][0]["value"].removeprefix("dicom-series:")
        return [entity_id for entity_id, series_uid in self.entities.items() if series_uid == uid]

    async def attach_metadata(self, entity_id, key, data, artifacts=None):
        self._record("attach", entity_id, key)
        request = httpx.Request("POST", f"http://data-api/v1/entities/{entity_id}/metadata")
        if entity_id not in self.entities:
            response = httpx.Response(404, json={"detail": "Entity not found"}, request=request)
            raise httpx.HTTPStatusError("Client error '404 Not Found'", request=request, response=response)
        if self.refuse:
            response = httpx.Response(400, json={"detail": self.refuse}, request=request)
            raise httpx.HTTPStatusError("Client error '400 Bad Request'", request=request, response=response)
        self.entries[entity_id] = {key: data}

    def named(self, name):
        return [call for call in self.calls if call[0] == name]


@pytest.fixture
def module(monkeypatch):
    monkeypatch.setitem(sys.modules, "data_api", types.SimpleNamespace(DataClient=None, StorageClient=None))
    spec = importlib.util.spec_from_file_location("local_data_api_dicomweb_entry_operator", OPERATOR_PATH)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def run(module, tmp_path, monkeypatch):
    """``run(data_api, ...)`` runs the operator on run-1, whose batch ``run.add_series`` fills: each batch element
    holds its series' DICOM files in ``input`` and, as the upload leaves it, the list of its entities in ``upload``.
    It holds SERIES with two instances and its entity e-1 in project lung."""
    batch = tmp_path / "run-1" / "batch"

    def add_series(series_uid=SERIES, entities=(("e-1", LUNG),), instances=(("1.2.3.1", 1), ("1.2.3.2", 2)), **values):
        element = batch / series_uid
        for sop_uid, number in instances:
            write(element / "input" / f"{sop_uid}.dcm", sop_uid, number, SeriesInstanceUID=series_uid, **values)
        if entities is not None:
            (element / "upload").mkdir()
            lines = [{"series_uid": series_uid, "project": project["id"], "entity_id": e} for e, project in entities]
            (element / "upload" / "entities.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        return element

    def start(data_api, **operator_kwargs):
        start.constructed = []
        monkeypatch.setattr(module, "DataClient", lambda **kwargs: start.constructed.append(kwargs) or data_api)
        with patch.object(KaapanaPythonBaseOperator, "__init__", lambda self, **kwargs: None):
            op = module.LocalDataApiDicomwebEntryOperator(
                dag=None, input_operator=None, dicom_dir="input", **operator_kwargs
            )
        op.airflow_workflow_dir, op.batch_name, op.operator_in_dir = str(tmp_path), "batch", "upload"
        op.start(ds=None, dag_run=types.SimpleNamespace(run_id="run-1", conf={}))
        return data_api

    start.add_series = add_series
    add_series()
    return start


def test_the_schema_of_the_default_attributes_types_and_levels_each_one_and_requires_the_core(module) -> None:
    assert module.entry_schema(*module.entry_attributes(module.STUDY_ATTRIBUTES, module.SERIES_ATTRIBUTES)) == (
        DEFAULT_SCHEMA
    )


def test_the_value_multiplicity_and_representation_type_a_property(module) -> None:
    levels = module.entry_attributes(["ModalitiesInStudy"], ["ImageType", "PixelSpacing", "Rows", "SliceThickness"])

    assert module.entry_schema(*levels)["properties"] == {
        "ModalitiesInStudy": {"type": "array", "items": {"type": ["string", "null"]}, "x-level": "study"},
        "StudyInstanceUID": {"type": "string", "x-level": "study"},
        "ImageType": {"type": "array", "items": {"type": ["string", "null"]}, "x-level": "series"},
        "PixelSpacing": {"type": "array", "items": {"type": ["number", "null"]}, "x-level": "series"},
        "Rows": {"type": "integer", "x-level": "series"},
        "SliceThickness": {"type": "number", "x-level": "series"},
        "SeriesInstanceUID": {"type": "string", "x-level": "series"},
        "Modality": {"type": "string", "x-level": "series"},
        "NumberOfSeriesRelatedInstances": {"type": "integer", "x-level": "series"},
    }


def test_the_attributes_are_told_apart_by_level(module) -> None:
    study, series = module.entry_attributes(module.STUDY_ATTRIBUTES, module.SERIES_ATTRIBUTES)

    assert [attribute.keyword for attribute in study][:2] == ["StudyInstanceUID", "StudyDate"]
    assert [attribute.keyword for attribute in series] == [
        "SeriesInstanceUID",
        "Modality",
        "SeriesNumber",
        "SeriesDescription",
        "SeriesDate",
        "SeriesTime",
        "NumberOfSeriesRelatedInstances",
    ]


@pytest.mark.parametrize(
    "dataset, value",
    [
        ({"00100010": {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane", "Ideographic": "x"}]}}, "Doe^Jane"),
        ({"00100010": {"vr": "PN", "Value": [{"Phonetic": "do^jane"}]}}, None),
        ({"00100010": {"vr": "PN", "Value": None}}, None),
        ({"00100010": {"vr": "PN"}}, None),
        ({}, None),
        ({"00100010": {"vr": "PN", "Value": ["Doe^Jane"]}}, "Doe^Jane"),
    ],
    ids=["alphabetic", "no-alphabetic", "null-value", "no-value", "absent", "plain-string"],
)
def test_a_person_name_is_its_alphabetic_component(module, dataset, value) -> None:
    assert module.Attribute.of("PatientName").read(dataset) == value


@pytest.mark.parametrize(
    "keyword, values, read",
    [
        ("SeriesNumber", [3], 3),
        ("SeriesNumber", ["12"], 12),
        ("SeriesNumber", [4.0], 4),
        ("SliceThickness", ["1.25"], 1.25),
        ("SliceThickness", [2], 2.0),
        ("PixelSpacing", [None, "0.5"], [None, 0.5]),
        ("ImageType", ["ORIGINAL", "", "AXIAL"], ["ORIGINAL", None, "AXIAL"]),
        ("ImageType", [None, ""], None),
    ],
)
def test_values_keep_their_type_and_positions(module, keyword, values, read) -> None:
    attribute = module.Attribute.of(keyword)

    assert attribute.read({attribute.tag: {"Value": values}}) == read


@pytest.mark.parametrize(
    "keyword, element",
    [
        ("SeriesNumber", {"Value": [3.7]}),
        ("SeriesNumber", {"Value": [True]}),
        ("SeriesNumber", {"Value": ["twelve"]}),
        ("SeriesNumber", {"Value": [[3]]}),
        ("SliceThickness", {"Value": ["NaN"]}),
        ("SliceThickness", {"Value": [float("inf")]}),
        ("SliceThickness", {"Value": [10**400]}),
        ("SeriesDescription", {"Value": [{"a": 1}]}),
        ("SeriesDescription", {"Value": [["x"]]}),
        ("SeriesDescription", {"Value": [7]}),
        ("Modality", {"Value": "CT"}),
        ("Modality", ["CT"]),
    ],
)
def test_a_value_the_entry_cannot_hold_is_refused(module, keyword, element) -> None:
    attribute = module.Attribute.of(keyword)

    with pytest.raises(ValueError, match=keyword):
        attribute.read({attribute.tag: element})


@pytest.mark.parametrize(
    "keyword, value, element",
    [
        ("PatientID", "P-001", {"vr": "LO", "Value": ["P-001"]}),
        ("StudyDate", "20240131", {"vr": "DA", "Value": ["20240131"]}),
        ("PatientName", "Doe^Jane", {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane"}]}),
        ("SeriesNumber", 3, {"vr": "IS", "Value": [3]}),
        ("SliceThickness", 1.25, {"vr": "DS", "Value": [1.25]}),
        ("SliceThickness", 2.0, {"vr": "DS", "Value": [2.0]}),
        ("ImageType", ["ORIGINAL", None, "AXIAL"], {"vr": "CS", "Value": ["ORIGINAL", None, "AXIAL"]}),
        ("PixelSpacing", [None, 0.5], {"vr": "DS", "Value": [None, 0.5]}),
        ("ReferencedFrameNumber", [1, 2], {"vr": "IS", "Value": [1, 2]}),
        ("OtherPatientNames", ["Doe^J", None], {"vr": "PN", "Value": [{"Alphabetic": "Doe^J"}, None]}),
        ("PatientID", None, {"vr": "LO"}),
        ("ImageType", None, {"vr": "CS"}),
    ],
)
def test_a_dicom_json_attribute_is_read_as_its_entry_value(module, keyword, value, element) -> None:
    attribute = module.Attribute.of(keyword)

    # As JSON, so that a number keeps its type: 2.0 is not 2.
    assert json.dumps(attribute.read({attribute.tag: element})) == json.dumps(value)


@pytest.mark.parametrize(
    "study, series, message",
    [
        (["NotAKeyword"], [], "'NotAKeyword' is not a keyword of the DICOM dictionary"),
        (["00100010"], [], "'00100010' is not a keyword"),
        (["patientname"], [], "'patientname' is not a keyword"),
        ([], ["ReferencedImageSequence"], "ReferencedImageSequence has value representation SQ"),
        ([], ["PixelData"], "PixelData has value representation OB or OW"),
        (["PatientID", "Modality"], [], "Modality is in both the study and the series attributes"),
        ([], ["StudyDate", "StudyInstanceUID"], "StudyInstanceUID is in both"),
    ],
)
def test_lists_the_entry_cannot_hold_fail_the_dag_when_it_loads(module, study, series, message) -> None:
    with pytest.raises(ValueError, match=message):
        module.LocalDataApiDicomwebEntryOperator(
            dag=None, input_operator=None, dicom_dir="input", study_attributes=study, series_attributes=series
        )


# Single-valued; with the 18 of the defaults, a series search aggregates 17 + len(_MORE).
_MORE = [
    "PatientAge",
    "PatientSize",
    "PatientWeight",
    "EthnicGroup",
    "Occupation",
    "IssuerOfPatientID",
    "PatientComments",
    "InstitutionName",
    "Manufacturer",
    "ManufacturerModelName",
    "StationName",
    "BodyPartExamined",
    "ProtocolName",
    "SliceThickness",
    "KVP",
    "SequenceName",
    "PatientPosition",
]


@pytest.mark.parametrize("more, excess", [(15, 0), (16, 1), (17, 2)])
def test_a_search_must_aggregate_every_single_valued_attribute_in_one_request(module, more, excess) -> None:
    study = [*module.STUDY_ATTRIBUTES, *_MORE[:8]]
    # A multi-valued attribute is not aggregated, so it does not count.
    series = [*module.SERIES_ATTRIBUTES, "ImageType", *_MORE[8:more]]

    if not excess:
        module.entry_attributes(study, series)
        return
    with pytest.raises(
        ValueError,
        match=rf"^{excess} single-valued attribute\(s\) too many: a series search aggregates all but "
        r"SeriesInstanceUID, and data-api at most 32 per request$",
    ):
        module.entry_attributes(study, series)


def test_multi_valued_attributes_keep_their_positions_and_numbers_are_numbers(module, tmp_path) -> None:
    for n, sop_uid in enumerate(("1.2.3.1", "1.2.3.2"), start=1):
        write(
            tmp_path / f"{sop_uid}.dcm",
            sop_uid,
            n,
            ImageType=["ORIGINAL", "", "AXIAL"],
            ModalitiesInStudy=["CT", ""],
            SeriesNumber="12",
        )
    levels = module.entry_attributes(
        ["ModalitiesInStudy", "AccessionNumber"], ["ImageType", "PixelSpacing", "SeriesNumber"]
    )

    entry = module.series_entry(sorted(tmp_path.glob("*.dcm")), SERIES, *levels)

    assert entry["ImageType"] == ["ORIGINAL", None, "AXIAL"]
    assert entry["ModalitiesInStudy"] == ["CT", None]
    assert entry["PixelSpacing"] == [0.7, 0.75]
    assert entry["SeriesNumber"] == 12
    assert "AccessionNumber" not in entry


def test_files_below_the_input_dir_count_and_files_of_another_series_do_not(module, tmp_path) -> None:
    write(tmp_path / "1.dcm", "1.2.3.1", 1)
    write(tmp_path / "nested" / "2.dcm", "1.2.3.2", 2)
    write(tmp_path / "3.dcm", "1.2.3.3", 3, SeriesInstanceUID="1.2.9")
    levels = module.entry_attributes(module.STUDY_ATTRIBUTES, module.SERIES_ATTRIBUTES)

    entry = module.series_entry(sorted(tmp_path.rglob("*.dcm")), SERIES, *levels)

    assert entry["NumberOfSeriesRelatedInstances"] == 2


@pytest.mark.parametrize(
    "instances, chosen",
    [
        ([("1.2.3.9", 2), ("1.2.3.8", 1), ("1.2.3.5", None), ("1.2.3.6", 1)], "1.2.3.6"),
        ([("1.2.3.1", "10"), ("1.2.3.2", 9)], "1.2.3.2"),
        ([("1.2.3.4", None), ("1.2.3.3", None)], "1.2.3.3"),
    ],
    ids=["lowest-number-then-uid", "numbers-as-numbers", "no-numbers"],
)
def test_the_representative_instance_is_chosen_whatever_the_file_order(module, tmp_path, instances, chosen) -> None:
    for sop_uid, number in instances:
        # Each instance's header names its own description, so the entry tells which one was read.
        write(tmp_path / f"{sop_uid}.dcm", sop_uid, number, SeriesDescription=sop_uid)
    paths = sorted(tmp_path.glob("*.dcm"))
    levels = module.entry_attributes(module.STUDY_ATTRIBUTES, module.SERIES_ATTRIBUTES)

    for ordered in (paths, paths[::-1]):
        assert module.series_entry(ordered, SERIES, *levels)["SeriesDescription"] == chosen


def test_a_value_pydicom_cannot_convert_is_left_out(module, tmp_path) -> None:
    path = tmp_path / "1.dcm"
    write(path, "1.2.3.1", 1, SeriesNumber="1234", SliceThickness="1234")
    # Bytes pydicom refuses to write: an integer string that is none, and a decimal string JSON cannot hold.
    raw = path.read_bytes()
    raw = raw.replace(b"\x20\x00\x11\x00IS\x04\x001234", b"\x20\x00\x11\x00IS\x04\x0012ab")
    path.write_bytes(raw.replace(b"\x18\x00\x50\x00DS\x04\x001234", b"\x18\x00\x50\x00DS\x04\x00NaN "))
    levels = module.entry_attributes(module.STUDY_ATTRIBUTES, [*module.SERIES_ATTRIBUTES, "SliceThickness"])

    entry = module.series_entry([path], SERIES, *levels)

    assert "SeriesNumber" not in entry and "SliceThickness" not in entry and entry["Modality"] == "CT"


def test_the_entry_of_the_default_attributes_is_written_to_the_listed_entity(run) -> None:
    data_api = run(FakeDataApi())

    assert data_api.entries == {"e-1": {"dicomweb": DEFAULT_ENTRY}}


def test_the_core_is_always_there_and_the_count_is_the_number_of_the_series_files(run) -> None:
    run.add_series("1.2.826.0.1.7.2", (("e-2", LIVER),), [(f"1.2.4.{n}", n) for n in range(1, 6)])
    data_api = FakeDataApi({"e-1": SERIES, "e-2": "1.2.826.0.1.7.2"})

    run(data_api, study_attributes=["PatientID"], series_attributes=[])

    assert data_api.entries["e-2"]["dicomweb"] == {
        "PatientID": "P-001",
        "StudyInstanceUID": STUDY,
        "SeriesInstanceUID": "1.2.826.0.1.7.2",
        "Modality": "CT",
        "NumberOfSeriesRelatedInstances": 5,
    }
    assert data_api.entries["e-1"]["dicomweb"]["NumberOfSeriesRelatedInstances"] == 2


@pytest.mark.parametrize(
    "change, message",
    [
        ({"Modality": None}, "the header has no Modality"),
        ({"StudyInstanceUID": None}, "the header has no StudyInstanceUID"),
    ],
)
def test_a_header_without_a_core_attribute_fails_its_series(run, change, message) -> None:
    run.add_series("1.2.826.0.1.7.2", (("e-2", LUNG),), [("1.2.4.1", 1)], **change)
    data_api = FakeDataApi({"e-1": SERIES, "e-2": "1.2.826.0.1.7.2"})

    with pytest.raises(RuntimeError, match=rf"failed for 1 of 2 series: 1\.2\.826\.0\.1\.7\.2: ValueError: {message}$"):
        run(data_api)

    assert list(data_api.entries) == ["e-1"]


def test_the_entry_goes_to_exactly_the_entities_listed_one_per_project(run, tmp_path) -> None:
    listed = [
        {"series_uid": SERIES, "project": p["id"], "entity_id": e} for e, p in (("e-lung", LUNG), ("e-liver", LIVER))
    ]
    (tmp_path / "run-1" / "batch" / SERIES / "upload" / "entities.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in listed)
    )
    # data-api holds the series in a third project too, which the upload did not write in this run.
    data_api = run(FakeDataApi({"e-lung": SERIES, "e-liver": SERIES, "e-admin": SERIES}))

    assert data_api.entries == {"e-lung": {"dicomweb": DEFAULT_ENTRY}, "e-liver": {"dicomweb": DEFAULT_ENTRY}}
    assert not data_api.named("query")


def test_a_batch_element_without_a_list_is_passed_over_and_the_others_get_their_entries(run, capsys) -> None:
    run.add_series("1.2.826.0.1.7.2", None, [("1.2.4.1", 1)])
    data_api = run(FakeDataApi({"e-1": SERIES, "e-2": "1.2.826.0.1.7.2"}))

    assert data_api.entries == {"e-1": {"dicomweb": DEFAULT_ENTRY}}
    assert "No entities listed for 1.2.826.0.1.7.2: the upload did not finish its series" in capsys.readouterr().out


def test_a_list_naming_an_entity_that_is_gone_fails_its_series_only(run) -> None:
    run.add_series("1.2.826.0.1.7.2", (("e-gone", LUNG),), [("1.2.4.1", 1)])
    data_api = FakeDataApi()

    with pytest.raises(
        RuntimeError, match=r"failed for 1 of 2 series: 1\.2\.826\.0\.1\.7\.2: HTTPStatusError: Client error '404"
    ):
        run(data_api)

    assert list(data_api.entries) == ["e-1"]


def test_the_schema_is_registered_when_missing(run) -> None:
    data_api = run(FakeDataApi())

    assert data_api.schema == DEFAULT_SCHEMA
    assert [call[0] for call in data_api.calls] == ["get-schema", "register", "attach"]


@pytest.mark.parametrize("schema", [DEFAULT_SCHEMA, {"type": "object"}], ids=["equal", "different"])
def test_a_registered_schema_is_left_alone(run, schema) -> None:
    registered = json.loads(json.dumps(schema))
    data_api = run(FakeDataApi(schema=registered))

    assert not data_api.named("register") and data_api.schema == schema
    assert data_api.named("attach") == [("attach", "e-1", "dicomweb")]


def test_an_entry_the_registered_schema_refuses_says_that_an_admin_must_update_it(run) -> None:
    data_api = FakeDataApi(schema={"type": "object", "additionalProperties": False})
    data_api.refuse = "Metadata entry 'dicomweb' violates schema: Additional properties are not allowed"

    with pytest.raises(
        RuntimeError,
        match=r"^dicomweb entry failed for 1 of 1 series: 1\.2\.826\.0\.1\.7\.1: RuntimeError: data-api refused the "
        r"dicomweb entry of entity e-1: Metadata entry 'dicomweb' violates schema: Additional properties are not "
        r"allowed\. If the registered dicomweb schema does not hold this operator's attributes, an admin must update "
        r"it$",
    ):
        run(data_api)


def test_the_schema_of_the_operators_lists_is_registered(run) -> None:
    data_api = run(FakeDataApi(), study_attributes=["PatientID"], series_attributes=[])

    assert list(data_api.schema["properties"]) == [
        "PatientID",
        "StudyInstanceUID",
        "SeriesInstanceUID",
        "Modality",
        "NumberOfSeriesRelatedInstances",
    ]


def test_an_unreachable_data_api_leaves_the_rest_of_the_batch_unprocessed(run) -> None:
    run.add_series("1.2.826.0.1.7.2", (("e-2", LUNG),), [("1.2.4.1", 1)])
    data_api = FakeDataApi({"e-1": SERIES, "e-2": "1.2.826.0.1.7.2"})
    data_api.fail["attach"] = httpx.ConnectError("connection refused")

    with pytest.raises(RuntimeError, match=r"failed for 2 of 2 series: .*ConnectError.*; .*: not processed$"):
        run(data_api)

    assert len(data_api.named("attach")) == 1


def test_the_client_asks_kaapanapy_for_a_token_per_request_and_spans_all_projects(module, run) -> None:
    run(FakeDataApi())

    assert run.constructed == [{"access_token": module.get_project_user_access_token}]
