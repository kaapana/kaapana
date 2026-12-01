import pytest
from app.record import Attribute, levels_of
from conftest import dicomweb_schema


def test_the_levels_are_those_the_schema_names() -> None:
    study, series = levels_of(dicomweb_schema())

    assert [attribute.keyword for attribute in study] == [
        "StudyInstanceUID",
        "StudyDate",
        "StudyTime",
        "AccessionNumber",
        "StudyDescription",
        "StudyID",
        "ReferringPhysicianName",
        "PatientName",
        "PatientID",
        "PatientBirthDate",
        "PatientSex",
    ]
    assert [attribute.keyword for attribute in series] == [
        "SeriesInstanceUID",
        "Modality",
        "SeriesNumber",
        "SeriesDescription",
        "SeriesDate",
        "SeriesTime",
        "NumberOfSeriesRelatedInstances",
    ]


def test_tag_value_representation_and_multiplicity_follow_from_the_keyword() -> None:
    schema = dicomweb_schema()
    schema["properties"]["PixelSpacing"] = {"type": "array", "x-level": "series"}

    *_, spacing = levels_of(schema)[1]

    assert (spacing.tag, spacing.vr, spacing.json_type, spacing.multiple) == ("00280030", "DS", "number", True)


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
def test_a_record_value_turns_into_its_dicom_json_attribute(keyword, value, element) -> None:
    assert Attribute.of(keyword).write(value) == element


@pytest.mark.parametrize(
    "keyword, sent, value",
    [
        ("SeriesNumber", "12", 12),
        ("SliceThickness", "1.25", 1.25),
        ("PatientName", "Doe^Jane", "Doe^Jane"),
        ("Modality", "", None),
    ],
)
def test_a_sent_value_is_read_as_the_record_holds_it(keyword, sent, value) -> None:
    assert Attribute.of(keyword)._value(sent) == value


@pytest.mark.parametrize(
    "keyword, sent", [("SeriesNumber", "3.7"), ("SeriesNumber", "twelve"), ("SliceThickness", "NaN")]
)
def test_a_sent_value_the_record_cannot_hold_is_refused(keyword, sent) -> None:
    with pytest.raises(ValueError, match=f"{keyword} cannot hold the value"):
        Attribute.of(keyword)._value(sent)
