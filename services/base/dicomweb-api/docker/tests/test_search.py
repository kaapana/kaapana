import asyncio
import json
import logging

import httpx
import pytest
import tokens
from app import record
from app.main import app
from conftest import (
    BUSY,
    CHANGED,
    ENTITY,
    PROJECT,
    REFUSED_TOKEN,
    UNSERVABLE,
    dicomweb_schema,
    instance,
    search_entity,
    search_record,
)
from fastapi.testclient import TestClient

_OTHER = "0b6e3c1d-5f2a-4c7e-8d90-1a2b3c4d5e6f"
_USER = tokens.headers(tokens.token(read=[PROJECT, _OTHER]))
_A, _B, _C, _D = (f"1.2.826.0.1.{n}" for n in range(1, 5))
_A1, _A2, _B1, _C1, _D1 = f"{_A}.1", f"{_A}.2", f"{_B}.1", f"{_C}.1", f"{_D}.1"
_QUERY, _AGGREGATE = ("POST", "/v1/entities/query"), ("POST", "/v1/entities/query/aggregate")
_STUDY_KEYWORDS = [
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
_SERIES_KEYWORDS = ["Modality", "SeriesNumber", "SeriesDescription", "SeriesDate", "SeriesTime"]
_FUZZY = "The fuzzymatching parameter is not supported. Only literal matching has been performed."
_ROUTES = ["/studies", "/series", f"/studies/{_A}/series", f"/studies/{_A}/instances"]


_STUDY_A = {
    "StudyDate": "20240301",
    "StudyTime": "101530.250",
    "AccessionNumber": "A1",
    "StudyDescription": "CT THORAX",
    "PatientName": "Doe^Jane",
    "PatientID": "P-001",
    "PatientBirthDate": "19700101",
    "PatientSex": "F",
}
_STUDY_B = {"StudyDate": "20240115", "StudyTime": "180030", "PatientName": "Roe^John", "PatientID": "P-002"}
# A, then D, which ties with A on StudyDate, then B, then C, which has no StudyDate. The derived series A2 lacks the
# AccessionNumber.
_A2_STUDY = {keyword: value for keyword, value in _STUDY_A.items() if keyword != "AccessionNumber"}
_RECORDS = {
    "A1": search_record(
        _A, _A1, "CT", 2, SeriesNumber=1, SeriesDescription="Lung 1.0", SeriesDate="20240301", **_STUDY_A
    ),
    "A2": search_record(_A, _A2, "SEG", 1, SeriesNumber=2, SeriesDescription="Lung segmentation", **_A2_STUDY),
    "B1": search_record(_B, _B1, "MR", 5, SeriesNumber=1, **_STUDY_B),
    "C1": search_record(_C, _C1, "CT", 3, PatientID="P-003", StudyDescription="A\\B"),
    "D1": search_record(_D, _D1, "CT", 4, StudyDate="20240301", PatientID="P-004"),
}
_ALL_STUDIES = [_A, _D, _B, _C]
_ALL_SERIES = [_A1, _A2, _B1, _C1, _D1]


@pytest.fixture(autouse=True)
def world(data_api, storage_api) -> dict:
    """The series entities by name; series A1 is held in a second project too, by the younger entity "A1 copy"."""
    data_api.schemas["dicomweb"] = dicomweb_schema()
    entities = {name: search_entity(data) for name, data in _RECORDS.items()}
    entities["A1 copy"] = search_entity(_RECORDS["A1"], _OTHER)
    data_api.entities = list(entities.values())
    return entities


def _get(path: str, headers=_USER) -> httpx.Response:
    return TestClient(app).get(path, headers=headers)


def _uids(response: httpx.Response, tag: str) -> list:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/dicom+json"
    return [dataset[tag]["Value"][0] for dataset in response.json()]


def _studies(path: str, headers=_USER) -> list:
    return _uids(_get(path, headers), "0020000D")


def _series(path: str) -> list:
    return _uids(_get(path), "0020000E")


def _aggregations(data_api) -> list:
    return [json.loads(request.content) for request in data_api.requests if request.url.path.endswith("/aggregate")]


def _greatest(*keywords: str) -> dict:
    return {keyword: {"op": "max", "field": f"metadata.dicomweb.{keyword}"} for keyword in keywords}


def _filter(keyword: str, op: str, value, ignore_case: bool = False) -> dict:
    node = {"type": "filter", "field": f"metadata.dicomweb.{keyword}", "op": op, "value": value}
    return {**node, "ignore_case": True} if ignore_case else node


def _all(*children: dict) -> dict:
    return {"type": "group", "op": "and", "children": list(children)}


_STUDY_NUMBERS = {
    "ModalitiesInStudy": {"op": "distinct", "field": "metadata.dicomweb.Modality"},
    "NumberOfStudyRelatedSeries": {"op": "count_distinct", "field": "metadata.dicomweb.SeriesInstanceUID"},
    "NumberOfStudyRelatedInstances": {"op": "sum", "field": "metadata.dicomweb.NumberOfSeriesRelatedInstances"},
}


@pytest.mark.parametrize("route", _ROUTES)
def test_every_search_route_needs_a_token_and_calls_no_service_without_one(storage_api, data_api, route) -> None:
    response = _get(route, headers={})

    assert response.status_code == 401
    assert storage_api.requests == data_api.requests == data_api.schema_reads == []


@pytest.mark.parametrize("route", _ROUTES)
def test_every_search_route_passes_on_the_401_of_a_token_data_api_refuses(storage_api, route) -> None:
    response = _get(route, headers={"Authorization": "Bearer not-a-jwt"})

    assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer")
    assert storage_api.requests == []


def test_a_study_is_answered_with_its_attributes_and_the_numbers_of_all_its_series() -> None:
    answer = _get("/studies").json()

    assert [dataset["0020000D"]["Value"][0] for dataset in answer] == _ALL_STUDIES
    assert answer[0] == {
        "0020000D": {"vr": "UI", "Value": [_A]},
        "00080020": {"vr": "DA", "Value": ["20240301"]},
        "00080030": {"vr": "TM", "Value": ["101530.250"]},
        "00080050": {"vr": "SH", "Value": ["A1"]},
        "00081030": {"vr": "LO", "Value": ["CT THORAX"]},
        "00200010": {"vr": "SH"},
        "00080090": {"vr": "PN"},
        "00100010": {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane"}]},
        "00100020": {"vr": "LO", "Value": ["P-001"]},
        "00100030": {"vr": "DA", "Value": ["19700101"]},
        "00100040": {"vr": "CS", "Value": ["F"]},
        "00080061": {"vr": "CS", "Value": ["CT", "SEG"]},
        "00201206": {"vr": "IS", "Value": [2]},
        # A1 counts once per project that holds it: the caller reads both and sent no Project header.
        "00201208": {"vr": "IS", "Value": [5]},
    }


def test_an_unfiltered_study_search_is_one_aggregate_query(data_api) -> None:
    assert _studies("/studies?limit=2&includefield=all") == [_A, _D]

    assert _aggregations(data_api) == [
        {
            "where": None,
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": {**_greatest(*_STUDY_KEYWORDS), **_STUDY_NUMBERS},
            "sort": {"by": "StudyDate", "direction": "desc"},
            "offset": 0,
            "limit": 2,
        }
    ]


def test_a_filtered_study_search_finds_its_page_then_answers_the_whole_studies(data_api) -> None:
    [a] = _get("/studies?AccessionNumber=A1").json()

    # A2, which lacks the AccessionNumber, still counts.
    assert (a["0020000D"], a["00080050"], a["00080061"], a["00201206"], a["00201208"]) == (
        {"vr": "UI", "Value": [_A]},
        {"vr": "SH", "Value": ["A1"]},
        {"vr": "CS", "Value": ["CT", "SEG"]},
        {"vr": "IS", "Value": [2]},
        {"vr": "IS", "Value": [5]},
    )
    assert [request.url.path for request in data_api.requests] == ["/v1/entities/query/aggregate"] * 2
    assert _aggregations(data_api) == [
        {
            "where": _all(_filter("AccessionNumber", "in", ["A1"], ignore_case=True)),
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": _greatest("StudyDate"),
            "sort": {"by": "StudyDate", "direction": "desc"},
            "offset": 0,
            "limit": 1000,
        },
        {
            "where": _all(_filter("StudyInstanceUID", "in", [_A])),
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": {**_greatest(*_STUDY_KEYWORDS), **_STUDY_NUMBERS},
            "offset": 0,
            "limit": 1,
        },
    ]


@pytest.mark.parametrize(
    "query, calls",
    [
        ("", 1),
        (f"StudyInstanceUID={_A}", 1),
        (f"0020000D={_A}%5C{_B}", 1),
        (f"StudyInstanceUID={_A},{_D}&StudyInstanceUID={_B}&PatientName=&ModalitiesInStudy=*", 1),
        (f"StudyInstanceUID={_A}&PatientID=P-001", 2),
        (f"StudyInstanceUID={_A}&ModalitiesInStudy=CT", 2),
    ],
)
def test_only_a_filter_besides_the_study_uid_takes_a_second_call(data_api, query, calls) -> None:
    assert _get(f"/studies?{query}").status_code == 200

    assert len(_aggregations(data_api)) == calls


def test_a_study_uid_filter_on_the_group_key_is_sent_with_all_aggregates(data_api) -> None:
    assert _studies(f"/studies?StudyInstanceUID={_B},{_A}") == [_A, _B]

    assert _aggregations(data_api) == [
        {
            "where": _all(_filter("StudyInstanceUID", "in", [_B, _A])),
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": {**_greatest(*_STUDY_KEYWORDS), **_STUDY_NUMBERS},
            "sort": {"by": "StudyDate", "direction": "desc"},
            "offset": 0,
            "limit": 1000,
        }
    ]


@pytest.mark.parametrize("also", ["PatientID=P-00*", "ModalitiesInStudy=CT,SEG,MR", "StudyDate=20240101-"])
def test_the_one_call_and_the_two_call_answers_are_the_same(data_api, also) -> None:
    one = _get(f"/studies?StudyInstanceUID={_A},{_B}")
    two = _get(f"/studies?StudyInstanceUID={_A},{_B}&{also}")

    assert len(_aggregations(data_api)) == 3
    assert one.status_code == two.status_code == 200
    assert one.json() == two.json()
    assert [dataset["0020000D"]["Value"][0] for dataset in one.json()] == [_A, _B]


def test_a_study_matches_only_if_one_series_meets_every_condition() -> None:
    response = _get("/studies?ModalitiesInStudy=SEG&AccessionNumber=A1")

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "query, studies",
    [
        ("", _ALL_STUDIES),
        ("PatientID=P-002", [_B]),
        ("00100020=P-002", [_B]),
        ("PatientID=P-001&StudyDate=20240301", [_A]),
        (f"StudyInstanceUID={_C},{_A}", [_A, _C]),
        (f"0020000D={_C}%5C{_B}", [_B, _C]),
        (f"StudyInstanceUID={_D}&StudyInstanceUID={_A}", [_A, _D]),
        ("StudyInstanceUID=", _ALL_STUDIES),
        ("PatientName=Doe*", [_A]),
        ("PatientName=*doe*", [_A]),
        ("PatientName=DOE%5EJANE", [_A]),
        ("PatientID=p-001", [_A]),
        ("StudyDescription=*thorax*", [_A]),
        ("AccessionNumber=a1", [_A]),
        ("00100010=*oe%5EJ*", [_A, _B]),
        ("PatientID=*4", [_D]),
        ("PatientName=*", _ALL_STUDIES),
        ("PatientName=", _ALL_STUDIES),
        ("StudyDescription=CT%20THORAX", [_A]),
        ("StudyDescription=*%5C*", [_C]),
        ("AccessionNumber=A1", [_A]),
        ("StudyDate=20240115", [_B]),
        ("StudyDate=20240201-", [_A, _D]),
        ("00080020=-20240201", [_B]),
        ("StudyDate=20240101-20240201", [_B]),
        ("StudyTime=101530.250", [_A]),
        ("StudyTime=-1800", [_A, _B]),
        ("00080030=1016-", [_B]),
        ("includefield=00081030,00080060&includefield=all", _ALL_STUDIES),
    ],
)
def test_a_study_search_matches(query, studies) -> None:
    assert _studies(f"/studies?{query}") == studies


def test_modalities_in_study_finds_studies_by_one_series_and_answers_the_whole_study(data_api) -> None:
    answer = _get("/studies?ModalitiesInStudy=SEG").json()

    assert [
        (dataset["0020000D"], dataset["00080061"], dataset["00201206"], dataset["00201208"]) for dataset in answer
    ] == [
        (
            {"vr": "UI", "Value": [_A]},
            {"vr": "CS", "Value": ["CT", "SEG"]},
            {"vr": "IS", "Value": [2]},
            {"vr": "IS", "Value": [5]},
        )
    ]
    assert _aggregations(data_api) == [
        {
            "where": _all(_filter("Modality", "in", ["SEG"])),
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": _greatest("StudyDate"),
            "sort": {"by": "StudyDate", "direction": "desc"},
            "offset": 0,
            "limit": 1000,
        },
        {
            "where": _all({"type": "filter", "field": "metadata.dicomweb.StudyInstanceUID", "op": "in", "value": [_A]}),
            "group_by": "metadata.dicomweb.StudyInstanceUID",
            "aggregates": {**_greatest(*_STUDY_KEYWORDS), **_STUDY_NUMBERS},
            "offset": 0,
            "limit": 1,
        },
    ]


@pytest.mark.parametrize(
    "query, studies",
    [
        ("00080061=MR,SEG", [_A, _B]),
        ("ModalitiesInStudy=MR%5CSEG&PatientID=P-002", [_B]),
        ("ModalitiesInStudy=M*", [_B]),
        ("ModalitiesInStudy=CT", [_A, _D, _C]),
        ("ModalitiesInStudy=CT&limit=2&offset=1", [_D, _C]),
        ("ModalitiesInStudy=", _ALL_STUDIES),
    ],
)
def test_modalities_in_study_keeps_the_order_and_paging_of_the_matching_studies(query, studies) -> None:
    assert _studies(f"/studies?{query}") == studies


def test_modalities_in_study_that_no_series_has_is_204_after_one_call(data_api) -> None:
    response = _get("/studies?ModalitiesInStudy=US")

    assert (response.status_code, response.content) == (204, b"")
    assert len(data_api.requests) == 1


@pytest.mark.parametrize(
    "path, everything",
    [("/studies", _ALL_STUDIES), ("/studies?ModalitiesInStudy=CT", [_A, _D, _C]), ("/series", _ALL_SERIES)],
)
def test_pages_follow_one_stable_order(path, everything) -> None:
    tag = "0020000E" if path == "/series" else "0020000D"
    separator = "&" if "?" in path else "?"

    pages = [_uids(_get(f"{path}{separator}limit=2&offset={offset}"), tag) for offset in range(0, len(everything), 2)]

    assert [uid for page in pages for uid in page] == everything
    assert _get(f"{path}{separator}offset={len(everything)}").status_code == 204


def test_a_limit_above_the_maximum_asks_for_the_maximum_and_limit_0_calls_nothing(data_api) -> None:
    assert _studies("/studies?limit=5000") == _ALL_STUDIES
    assert _aggregations(data_api)[0]["limit"] == 1000

    data_api.requests.clear()
    response = _get("/series?limit=0")

    assert (response.status_code, data_api.requests) == (204, [])


def test_a_series_within_a_study_is_answered_with_the_series_attributes_and_the_study_uid() -> None:
    answer = _get(f"/studies/{_A}/series").json()

    assert answer[0] == {
        "0020000D": {"vr": "UI", "Value": [_A]},
        "0020000E": {"vr": "UI", "Value": [_A1]},
        "00080060": {"vr": "CS", "Value": ["CT"]},
        "00200011": {"vr": "IS", "Value": [1]},
        "0008103E": {"vr": "LO", "Value": ["Lung 1.0"]},
        "00080021": {"vr": "DA", "Value": ["20240301"]},
        "00080031": {"vr": "TM"},
        "00201209": {"vr": "IS", "Value": [2]},
        "00081190": {"vr": "UR", "Value": [f"http://testserver/studies/{_A}/series/{_A1}"]},
    }
    assert [dataset["0020000E"]["Value"][0] for dataset in answer] == [_A1, _A2]


def test_a_series_across_studies_is_answered_with_the_study_attributes_too(data_api) -> None:
    answer = _get(f"/series?StudyInstanceUID={_B}").json()

    assert answer == [
        {
            "0020000D": {"vr": "UI", "Value": [_B]},
            "00080020": {"vr": "DA", "Value": ["20240115"]},
            "00080030": {"vr": "TM", "Value": ["180030"]},
            "00080050": {"vr": "SH"},
            "00081030": {"vr": "LO"},
            "00200010": {"vr": "SH"},
            "00080090": {"vr": "PN"},
            "00100010": {"vr": "PN", "Value": [{"Alphabetic": "Roe^John"}]},
            "00100020": {"vr": "LO", "Value": ["P-002"]},
            "00100030": {"vr": "DA"},
            "00100040": {"vr": "CS"},
            "0020000E": {"vr": "UI", "Value": [_B1]},
            "00080060": {"vr": "CS", "Value": ["MR"]},
            "00200011": {"vr": "IS", "Value": [1]},
            "0008103E": {"vr": "LO"},
            "00080021": {"vr": "DA"},
            "00080031": {"vr": "TM"},
            "00201209": {"vr": "IS", "Value": [5]},
            "00081190": {"vr": "UR", "Value": [f"http://testserver/studies/{_B}/series/{_B1}"]},
        }
    ]
    assert _aggregations(data_api) == [
        {
            "where": _all(_filter("StudyInstanceUID", "in", [_B])),
            "group_by": "metadata.dicomweb.SeriesInstanceUID",
            "aggregates": _greatest(
                "StudyInstanceUID", *_STUDY_KEYWORDS, *_SERIES_KEYWORDS, "NumberOfSeriesRelatedInstances"
            ),
            "offset": 0,
            "limit": 1000,
        }
    ]


def test_a_series_search_within_a_study_filters_on_the_study(data_api) -> None:
    assert _series(f"/studies/{_A}/series?Modality=SEG") == [_A2]

    [aggregation] = _aggregations(data_api)
    assert aggregation["where"] == _all(_filter("Modality", "in", ["SEG"]), _filter("StudyInstanceUID", "eq", _A))
    assert aggregation["aggregates"] == _greatest(
        "StudyInstanceUID", *_SERIES_KEYWORDS, "NumberOfSeriesRelatedInstances"
    )


@pytest.mark.parametrize(
    "path, series",
    [
        ("/series", _ALL_SERIES),
        ("/series?Modality=CT", [_A1, _C1, _D1]),
        ("/series?00080060=SEG,MR", [_A2, _B1]),
        ("/series?Modality=S*", [_A2]),
        ("/series?0008103e=Lung*", [_A1, _A2]),
        ("/series?SeriesDescription=*SEGMENT*", [_A2]),
        ("/series?SeriesDescription=Lung%201.0", [_A1]),
        ("/series?SeriesNumber=2", [_A2]),
        ("/series?00200011=1", [_A1, _B1]),
        ("/series?NumberOfSeriesRelatedInstances=5", [_B1]),
        ("/series?SeriesDate=20240301", [_A1]),
        ("/series?SeriesDate=-20240301", [_A1]),
        ("/series?PatientID=P-002", [_B1]),
        ("/series?PatientName=*Jane", [_A1, _A2]),
        (f"/series?SeriesInstanceUID={_D1}&SeriesInstanceUID={_A1}", [_A1, _D1]),
        (f"/series?0020000E={_D1},{_B1}", [_B1, _D1]),
        (f"/series?StudyInstanceUID={_A}&Modality=CT", [_A1]),
        (f"/studies/{_A}/series", [_A1, _A2]),
        (f"/studies/{_A}/series?SeriesNumber=2", [_A2]),
        (f"/studies/{_A}/series?PatientID=P-001", [_A1, _A2]),
    ],
)
def test_a_series_search_matches(path, series) -> None:
    assert _series(path) == series


@pytest.mark.parametrize(
    "path",
    [
        "/studies?PatientID=nobody",
        "/studies?StudyDate=-20231231",
        "/series?Modality=US",
        "/series?Modality=ct",
        f"/studies/{_A}/series?Modality=MR",
        "/studies/1.2.9/series",
        "/studies?offset=4",
    ],
)
def test_a_search_that_matches_nothing_is_204(path) -> None:
    response = _get(path)

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "path, detail",
    [
        ("/studies?Modality=CT", "Unsupported query parameter 'Modality'"),
        ("/studies?SeriesDescription=Lung", "Unsupported query parameter 'SeriesDescription'"),
        ("/studies?patientid=P-001", "Unsupported query parameter 'patientid'"),
        ("/studies?00080060=CT", "Unsupported query parameter '00080060'"),
        ("/studies?NumberOfStudyRelatedSeries=2", "Unsupported query parameter 'NumberOfStudyRelatedSeries'"),
        ("/series?ModalitiesInStudy=CT", "Unsupported query parameter 'ModalitiesInStudy'"),
        ("/series?00100010.00100020=x", "Unsupported query parameter '00100010.00100020'"),
        ("/studies?PatientName=Do%3F", "The ? wildcard in PatientName cannot be matched"),
        ("/studies?ModalitiesInStudy=C%3F", "The ? wildcard in ModalitiesInStudy cannot be matched"),
        ("/studies?00080061=CT,M%3F", "The ? wildcard in ModalitiesInStudy cannot be matched"),
        ("/studies?PatientName=*&PatientName=Do%3F", "The ? wildcard in PatientName cannot be matched"),
        ("/studies?StudyDate=&StudyDate=2024-01-01", "Invalid StudyDate '2024-01-01'"),
        ("/series?0008103E=Lung%3F*", "The ? wildcard in SeriesDescription cannot be matched"),
        ("/studies?limit=-1", "Invalid limit '-1'"),
        ("/series?offset=x", "Invalid offset 'x'"),
        ("/studies?limit=1000000000", "Invalid limit '1000000000'"),
        ("/series?offset=1000000000", "Invalid offset '1000000000'"),
        ("/studies?StudyDate=2024-01-01", "Invalid StudyDate '2024-01-01'"),
        ("/studies?StudyDate=2024*", "Invalid StudyDate '2024*'"),
        ("/studies?StudyDate=-", "Invalid StudyDate '-'"),
        ("/studies?StudyTime=10:15", "Invalid StudyTime '10:15'"),
        ("/studies?StudyInstanceUID=1.2.*", "Invalid StudyInstanceUID '1.2.*'"),
        ("/series?SeriesNumber=one", "Invalid SeriesNumber 'one'"),
        ("/series?SeriesNumber=1-2", "Invalid SeriesNumber '1-2'"),
        ("/studies/1..2/series", "Invalid StudyInstanceUID '1..2'"),
        ("/studies/1..2/instances", "Invalid StudyInstanceUID '1..2'"),
        (f"/studies/{_A}/instances?PatientID=P-001", "Unsupported query parameter 'PatientID'"),
        (f"/studies/{_A}/instances?limit=x", "Invalid limit 'x'"),
        (f"/studies/{_A}/instances?Modality=C%3F", "The ? wildcard in Modality cannot be matched"),
        (f"/studies/{_A}/instances?SeriesNumber=x", "Invalid SeriesNumber 'x'"),
    ],
)
def test_a_parameter_that_cannot_be_matched_is_400_before_any_query(storage_api, data_api, path, detail) -> None:
    response = _get(path)

    assert (response.status_code, response.json()["detail"]) == (400, detail)
    assert storage_api.requests == data_api.requests == []


def test_a_multi_valued_attribute_matches_single_values_and_is_not_answered(data_api, world) -> None:
    data_api.schemas["dicomweb"]["properties"]["ImageType"] = {
        "type": "array",
        "items": {"type": ["string", "null"]},
        "x-level": "series",
    }
    world["A1"]["metadata"][1]["data"]["ImageType"] = ["ORIGINAL", "PRIMARY", "AXIAL"]
    world["B1"]["metadata"][1]["data"]["ImageType"] = ["DERIVED", "SECONDARY"]

    assert _series("/series?ImageType=AXIAL") == [_A1]
    assert _series("/series?00080008=PRIMARY%5CSECONDARY") == [_A1, _B1]
    assert "ImageType" not in _aggregations(data_api)[0]["aggregates"]
    assert all("00080008" not in dataset for dataset in _get("/series").json())
    response = _get("/series?ImageType=AX*")
    assert (response.status_code, response.json()["detail"]) == (
        400,
        "ImageType has several values and matches only single values",
    )


@pytest.mark.parametrize(
    "path",
    [
        "/studies?PatientName=Doe*&fuzzymatching=true",
        "/studies?fuzzymatching=TRUE",
        "/series?fuzzymatching=True",
        f"/studies/{_A}/series?fuzzymatching=true",
        f"/studies/{_A}/instances?fuzzymatching=true",
    ],
)
def test_fuzzy_matching_is_literal_and_says_so(path) -> None:
    response = _get(path)

    assert response.headers["warning"] == f"299 http://testserver: {_FUZZY}"
    assert response.json()[0]["0020000D"] == {"vr": "UI", "Value": [_A]}


def test_the_fuzzy_matching_warning_comes_with_a_204_too_and_not_for_false() -> None:
    nothing = _get("/studies?PatientName=Nobody&fuzzymatching=true")
    literal = _get("/studies?fuzzymatching=false")

    assert (nothing.status_code, nothing.headers["warning"]) == (204, f"299 http://testserver: {_FUZZY}")
    assert literal.status_code == 200 and "warning" not in literal.headers


_GATEWAY = [("X-Forwarded-Prefix", "/dicomweb-api")]
_PROJECT_GATEWAY = [("X-Forwarded-Prefix", f"/project/{PROJECT[:8]}"), ("X-Forwarded-Prefix", "/dicomweb-api")]


@pytest.mark.parametrize(
    "forwarded, project, service",
    [
        (_GATEWAY, None, "/dicomweb-api"),
        (_PROJECT_GATEWAY, PROJECT, f"/project/{PROJECT}/dicomweb-api"),
        ([], None, "http://dicomweb-api.services.svc"),
    ],
    ids=["gateway", "gateway-project", "direct"],
)
def test_the_retrieve_urls_and_the_warning_lead_to_this_service_for_whoever_asked(forwarded, project, service) -> None:
    client = TestClient(app, base_url="http://dicomweb-api.services.svc", root_path="/dicomweb-api")
    headers = [*tokens.headers(tokens.token(read=[PROJECT]), project).items(), *forwarded]

    studies = client.get(f"/dicomweb-api/studies?StudyInstanceUID={_A}&fuzzymatching=true", headers=headers)
    series = client.get(f"/dicomweb-api/studies/{_A}/series", headers=headers)
    across = client.get(f"/dicomweb-api/series?SeriesInstanceUID={_B1}", headers=headers)

    assert studies.headers["warning"] == f"299 {service}: {_FUZZY}"
    # This service does not retrieve a whole study.
    assert "00081190" not in studies.json()[0]
    assert [dataset["00081190"]["Value"][0] for dataset in series.json()] == [
        f"{service}/studies/{_A}/series/{_A1}",
        f"{service}/studies/{_A}/series/{_A2}",
    ]
    assert across.json()[0]["00081190"]["Value"] == [f"{service}/studies/{_B}/series/{_B1}"]


@pytest.mark.parametrize("path", [*_ROUTES, "/studies?ModalitiesInStudy=CT"])
def test_the_callers_token_and_project_reach_data_api(storage_api, data_api, path) -> None:
    token = tokens.token(read=[PROJECT])

    assert _get(path, tokens.headers(token, PROJECT)).status_code == 200
    assert data_api.requests
    assert {
        (request.headers["authorization"], request.headers["project"])
        for request in data_api.requests + storage_api.requests
    } == {(f"Bearer {token}", f'{{"id": "{PROJECT}"}}')}


def test_a_series_held_in_two_projects_is_one_series(storage_api) -> None:
    reader = tokens.headers(tokens.token(**{"kaapana.ai/metadata": [f"read_{PROJECT}", f"read_{_OTHER}"]}))
    [series] = _get(f"/series?SeriesInstanceUID={_A1}", reader).json()
    [study] = _get(f"/studies?StudyInstanceUID={_A}", reader).json()
    [in_project] = _get(f"/studies?StudyInstanceUID={_A}", {**reader, "Project": json.dumps({"id": PROJECT})}).json()

    assert series["00201209"] == {"vr": "IS", "Value": [2]}
    assert _series(f"/studies/{_A}/series") == [_A1, _A2]
    assert study["00201206"] == in_project["00201206"] == {"vr": "IS", "Value": [2]}
    # Without a Project header the series' instances count once per project.
    assert (study["00201208"], in_project["00201208"]) == ({"vr": "IS", "Value": [5]}, {"vr": "IS", "Value": [3]})


def test_a_caller_sees_only_the_projects_it_may_read() -> None:
    reader = tokens.headers(tokens.token(**{"kaapana.ai/metadata": [f"read_{_OTHER}"]}))

    assert _studies("/studies", reader) == [_A]
    assert _get("/studies", reader).json()[0]["00201206"] == {"vr": "IS", "Value": [1]}


@pytest.mark.parametrize("path", [*_ROUTES, "/studies?ModalitiesInStudy=CT"])
def test_a_project_header_outside_the_callers_rights_is_data_apis_403(storage_api, path) -> None:
    reader = tokens.token(**{"kaapana.ai/metadata": [f"read_{PROJECT}"]})

    response = _get(path, tokens.headers(reader, _OTHER))

    assert (response.status_code, response.json()["detail"]) == (
        403,
        f"METADATA_READ is not granted in project {_OTHER}",
    )
    assert storage_api.requests == []


@pytest.mark.parametrize("path", [*_ROUTES, "/studies?ModalitiesInStudy=CT"])
@pytest.mark.parametrize(
    "refusal, answer",
    [
        ((400, "Invalid aggregate request"), (400, "Invalid aggregate request")),
        ((503, "busy"), (502, "data-api answered 503")),
        ((500, "Traceback"), (502, "data-api answered 500")),
    ],
    ids=["refused", "unavailable", "failed"],
)
def test_a_data_api_refusal_keeps_its_status_and_a_failure_is_502(storage_api, data_api, path, refusal, answer) -> None:
    data_api.refusals[_QUERY] = data_api.refusals[_AGGREGATE] = refusal

    response = _get(path)

    assert (response.status_code, response.json()["detail"]) == answer
    assert storage_api.requests == []


def test_a_group_too_large_to_answer_is_502(data_api) -> None:
    data_api.entities = [search_entity(search_record(_A, f"{_A}.{n}", f"M{n}")) for n in range(1001)]

    response = _get("/studies")

    assert (response.status_code, response.json()["detail"]) == (
        502,
        "data-api cannot answer the search: Aggregate 'ModalitiesInStudy' has more than 1000 distinct values in a group; "
        "narrow the query or use count_distinct",
    )


@pytest.mark.parametrize("path", ["/studies", "/studies?PatientID=P-001", "/series", f"/studies/{_A}/series"])
@pytest.mark.parametrize(
    "detail, answer",
    [
        ("The aggregation took longer than 25 s; narrow the query", (504, "The search took too long; narrow it")),
        (
            "limit 1000 × 2 distinct aggregates × 1000 values each could answer 2000000 values, more than 1000000; "
            "lower the limit or the number of distinct aggregates",
            (
                502,
                "data-api cannot answer the search: limit 1000 × 2 distinct aggregates × 1000 values each could "
                "answer 2000000 values, more than 1000000; lower the limit or the number of distinct aggregates",
            ),
        ),
        (
            [{"loc": ["body", "aggregates"], "msg": "too long"}],
            (502, "data-api cannot answer the search: data-api answered 422"),
        ),
    ],
    ids=["timeout", "budget", "invalid"],
)
def test_an_aggregation_data_api_cannot_answer_is_504_if_it_took_too_long_else_502(
    data_api, path, detail, answer
) -> None:
    data_api.refusals[_AGGREGATE] = (422, detail)

    response = _get(path)

    assert (response.status_code, response.json()["detail"]) == answer
    assert len(data_api.requests) == 1


def test_no_aggregation_answer_in_time_is_504_and_not_resent(data_api) -> None:
    handle = data_api.handle

    def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return handle(request)
        data_api.requests.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    data_api.handle = slow

    response = _get("/studies?PatientID=P-001")

    assert (response.status_code, response.json()["detail"]) == (504, "The search took too long; narrow it")
    assert len(data_api.requests) == 1


def _break_uid(entity: dict, keyword: str, uid: str) -> None:
    entity["metadata"][1]["data"][keyword] = uid


@pytest.mark.parametrize(
    "path, keyword, found, group",
    [
        ("/studies", "StudyInstanceUID", [_A, _D, _B], "1.2.x/../y"),
        ("/studies?PatientID=P*", "StudyInstanceUID", [_A, _D, _B], "1.2.x/../y"),
        ("/studies?ModalitiesInStudy=CT", "StudyInstanceUID", [_A, _D], "1.2.x/../y"),
        ("/series", "SeriesInstanceUID", [_A1, _A2, _B1, _D1], "1.2.x/../y"),
        ("/series", "StudyInstanceUID", [_A1, _A2, _B1, _D1], _C1),
    ],
)
def test_a_record_with_an_invalid_uid_is_left_out_and_logged_once(
    data_api, world, caplog, path, keyword, found, group
) -> None:
    _break_uid(world["C1"], keyword, "1.2.x/../y")
    tag = "0020000E" if path.startswith("/series") else "0020000D"

    with caplog.at_level(logging.WARNING, logger="app.search"):
        assert _uids(_get(path), tag) == found

    assert [record.getMessage() for record in caplog.records] == [
        f"Left out 1 search records with an invalid UID, first the group {group!r}"
    ]
    assert "1.2.x" not in json.dumps(_aggregations(data_api))


def test_a_series_with_an_invalid_uid_is_left_out_of_the_instances_of_its_study(storage_api, world, caplog) -> None:
    _study_instances(storage_api, world)
    _break_uid(world["A2"], "SeriesInstanceUID", "1.2.x")

    with caplog.at_level(logging.WARNING, logger="app.search"):
        answer = _get(f"/studies/{_A}/instances").json()

    assert [dataset["0020000E"]["Value"][0] for dataset in answer] == [_A1, _A1]
    assert [request.url.path.split("/")[3] for request in storage_api.requests] == [world["A1"]["id"]]
    assert [record.getMessage() for record in caplog.records] == [
        "Left out 1 search records with an invalid UID, first the series '1.2.x'"
    ]


_CT, _SEG = "1.2.840.10008.5.1.4.1.1.2", "1.2.840.10008.5.1.4.1.1.66.4"


def _study_instances(storage_api, world) -> None:
    """A1 holds 1.2.3.11 and 1.2.3.12, A2 1.2.3.21; the copy of A1 in the other project holds what no one reads."""
    storage_api.series_instances = {
        world["A1"]["id"]: [instance("1.2.3.11", 1), instance("1.2.3.12", 2)],
        world["A2"]["id"]: [instance("1.2.3.21", 1)],
        world["A1 copy"]["id"]: [instance("1.2.3.99", 1)],
    }
    for entry in storage_api.series_instances[world["A2"]["id"]]:
        entry["00080016"] = {"vr": "UI", "Value": [_SEG]}
        entry["00081190"] = {"vr": "UR", "Value": ["instances/1.2.3.21"]}


def test_the_instances_of_a_study_are_those_of_each_series_with_their_uids_and_urls(storage_api, world) -> None:
    _study_instances(storage_api, world)

    answer = _get(f"/studies/{_A}/instances").json()

    assert [
        (dataset["00080018"]["Value"][0], dataset["0020000D"]["Value"][0], dataset["0020000E"]["Value"][0])
        for dataset in answer
    ] == [("1.2.3.11", _A, _A1), ("1.2.3.12", _A, _A1), ("1.2.3.21", _A, _A2)]
    assert answer[2]["00081190"] == {
        "vr": "UR",
        "Value": [f"http://testserver/studies/{_A}/series/{_A2}/instances/1.2.3.21"],
    }
    assert sorted(request.url.path for request in storage_api.requests) == sorted(
        f"/v1/entities/{world[name]['id']}/dicom/instances" for name in ("A1", "A2")
    )


def test_the_series_of_a_study_are_found_across_pages_of_data_api(storage_api, data_api, world) -> None:
    _study_instances(storage_api, world)
    data_api.page_size = 1

    assert len(_get(f"/studies/{_A}/instances").json()) == 3
    [request, *_] = data_api.requests
    assert json.loads(request.content) == {
        "where": _filter("StudyInstanceUID", "eq", _A),
        "limit": 100,
        "metadata_keys": ["dicomweb"],
    }
    assert len(data_api.requests) == 3


@pytest.mark.parametrize(
    "query, found",
    [
        ("InstanceNumber=1", ["1.2.3.11", "1.2.3.21"]),
        ("SOPInstanceUID=1.2.3.12,1.2.3.21", ["1.2.3.12", "1.2.3.21"]),
        (f"SOPClassUID={_SEG}", ["1.2.3.21"]),
        ("offset=1&limit=1", ["1.2.3.12"]),
        ("offset=2", ["1.2.3.21"]),
        ("InstanceNumber=1&limit=1&offset=1", ["1.2.3.21"]),
        ("includefield=all&fuzzymatching=true", ["1.2.3.11", "1.2.3.12", "1.2.3.21"]),
    ],
)
def test_the_instances_of_a_study_match_and_page_as_within_one_series(storage_api, world, query, found) -> None:
    _study_instances(storage_api, world)

    answer = _get(f"/studies/{_A}/instances?{query}").json()

    assert [dataset["00080018"]["Value"][0] for dataset in answer] == found


@pytest.mark.parametrize("query", ["InstanceNumber=7", "offset=3"])
def test_the_instances_of_a_study_that_match_none_are_204(storage_api, world, query) -> None:
    _study_instances(storage_api, world)

    response = _get(f"/studies/{_A}/instances?{query}")

    assert (response.status_code, response.content) == (204, b"")


def test_the_instances_of_a_study_without_a_readable_series_are_404(storage_api) -> None:
    response = _get("/studies/1.2.9/instances")

    assert (response.status_code, response.json()["detail"]) == (404, "No study 1.2.9")
    assert storage_api.requests == []


@pytest.mark.parametrize(
    "refusal",
    [(404, f"Entity {ENTITY} has no location"), (404, "No instances"), (403, f"DATA_READ is not granted in {PROJECT}")],
    ids=["no-location", "no-instances", "no-right"],
)
def test_a_series_storage_api_will_not_list_is_left_out_of_the_instances_of_its_study(
    storage_api, world, refusal
) -> None:
    _study_instances(storage_api, world)
    listing = storage_api.handle

    def handle(request: httpx.Request) -> httpx.Response:
        if world["A1"]["id"] in request.url.path:
            storage_api.requests.append(request)
            return httpx.Response(refusal[0], json={"detail": refusal[1]})
        return listing(request)

    storage_api.handle = handle

    answer = _get(f"/studies/{_A}/instances").json()

    assert [dataset["00080018"]["Value"][0] for dataset in answer] == ["1.2.3.21"]
    assert len(storage_api.requests) == 2


@pytest.mark.parametrize("refusal", [(404, f"Entity {ENTITY} has no location"), (403, "DATA_READ is not granted")])
def test_a_study_none_of_whose_series_storage_api_lists_is_204(storage_api, refusal) -> None:
    storage_api.refusal = refusal

    response = _get(f"/studies/{_A}/instances")

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "refusal, answer",
    [
        ((400, f"Invalid locator of entity {ENTITY}"), (400, "storage-api answered 400")),
        ((406, "The PACS answers in none of the media types of Accept: x"),) * 2,
        ((501, "DICOM reads from a store of type 'nfs' are not supported yet"),) * 2,
        (UNSERVABLE, UNSERVABLE),
        (CHANGED, (409, "An instance changed while it was read; send the request again")),
        ((500, "Traceback (most recent call last)"), (502, "storage-api answered 500")),
        ((502, "DICOMweb endpoint unreachable"), (502, "storage-api answered 502")),
    ],
    ids=[
        "invalid",
        "not-acceptable",
        "not-implemented",
        "unservable-file",
        "changed-while-read",
        "failure",
        "pacs-down",
    ],
)
def test_any_other_storage_api_failure_fails_the_instances_of_the_study_with_a_fixed_detail(
    storage_api, refusal, answer
) -> None:
    storage_api.refusal = refusal

    response = _get(f"/studies/{_A}/instances")

    assert (response.status_code, response.json()["detail"]) == answer
    assert storage_api.clients_closed == 1


def test_a_busy_storage_api_fails_the_instances_of_the_study_with_its_retry_after(storage_api, world) -> None:
    _study_instances(storage_api, world)
    storage_api.refusal = BUSY

    response = _get(f"/studies/{_A}/instances?Modality=SEG")

    assert (response.status_code, response.headers["retry-after"]) == (503, "30")
    assert len(storage_api.requests) == 1


def test_a_token_storage_api_refuses_fails_the_instances_of_the_study_with_its_401(storage_api) -> None:
    storage_api.refusal = REFUSED_TOKEN

    response = _get(f"/studies/{_A}/instances")

    assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer")


@pytest.mark.parametrize(
    "query, series, found",
    [
        ("Modality=SEG", ["A2"], ["1.2.3.21"]),
        ("00080060=CT", ["A1"], ["1.2.3.11", "1.2.3.12"]),
        (f"SeriesInstanceUID={_A2},{_A1}", ["A1", "A2"], ["1.2.3.11", "1.2.3.12", "1.2.3.21"]),
        ("SeriesDescription=*SEGMENTATION", ["A2"], ["1.2.3.21"]),
        ("Modality=CT&InstanceNumber=2", ["A1"], ["1.2.3.12"]),
        ("Modality=CT,SEG&limit=1&offset=2", ["A1", "A2"], ["1.2.3.21"]),
        ("Modality=", ["A1", "A2"], ["1.2.3.11", "1.2.3.12", "1.2.3.21"]),
    ],
)
def test_the_series_attributes_select_the_series_of_a_study_whose_instances_are_listed(
    storage_api, data_api, world, query, series, found
) -> None:
    _study_instances(storage_api, world)

    answer = _get(f"/studies/{_A}/instances?{query}").json()

    assert [dataset["00080018"]["Value"][0] for dataset in answer] == found
    assert sorted(request.url.path.split("/")[3] for request in storage_api.requests) == sorted(
        world[name]["id"] for name in series
    )


def test_a_series_selection_is_sent_to_data_api_with_the_study(data_api) -> None:
    assert _get(f"/studies/{_A}/instances?Modality=SEG&SeriesDescription=lung*").status_code == 200

    [request] = data_api.requests
    assert json.loads(request.content)["where"] == _all(
        _filter("StudyInstanceUID", "eq", _A),
        _filter("Modality", "in", ["SEG"]),
        _filter("SeriesDescription", "matches", "lung*", ignore_case=True),
    )


@pytest.mark.parametrize("path", [f"/studies/{_A}/instances?Modality=PR", "/studies/1.2.9/instances?Modality=SR"])
def test_a_series_selection_that_matches_no_series_is_204_without_reading_storage_api(storage_api, path) -> None:
    response = _get(path)

    assert (response.status_code, response.content) == (204, b"")
    assert storage_api.requests == []


def test_the_instance_lists_of_a_study_are_read_eight_at_a_time(storage_api, data_api) -> None:
    data_api.entities = [search_entity(search_record(_A, f"{_A}.{n}")) for n in range(20)]
    reading, most = 0, 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal reading, most
        storage_api.requests.append(request)
        reading += 1
        most = max(most, reading)
        await asyncio.sleep(0.01)
        reading -= 1
        return httpx.Response(200, json=[instance("1.2.3.1", 1)])

    storage_api.handle = handle

    response = _get(f"/studies/{_A}/instances")

    assert (response.status_code, len(response.json()), most) == (200, 20, 8)


@pytest.fixture
def clock(monkeypatch) -> list:
    """The time the schema cache sees, in seconds; set its one element to move it."""
    now = [1000.0]
    monkeypatch.setattr(record, "monotonic", lambda: now[0])
    return now


def test_before_the_records_schema_is_registered_every_search_finds_nothing(storage_api, data_api) -> None:
    del data_api.schemas["dicomweb"]

    answers = [_get(path) for path in ("/studies?PatientID=P-001", "/series", f"/studies/{_A}/series")]
    instances = _get(f"/studies/{_A}/instances")

    assert [(answer.status_code, answer.content) for answer in answers] == [(204, b"")] * 3
    assert (instances.status_code, instances.json()["detail"]) == (404, f"No study {_A}")
    assert data_api.requests == storage_api.requests == []
    assert len(data_api.schema_reads) == 1


def test_a_search_matches_and_answers_an_attribute_at_the_level_the_schema_names(data_api) -> None:
    data_api.schemas["dicomweb"]["properties"]["PatientID"]["x-level"] = "series"

    refused = _get("/studies?PatientID=P-001")
    studies = _get("/studies").json()
    series = _get(f"/studies/{_A}/series?PatientID=P-001").json()

    assert (refused.status_code, refused.json()["detail"]) == (400, "Unsupported query parameter 'PatientID'")
    assert all("00100020" not in study for study in studies)
    assert [(found["0020000E"]["Value"], found["00100020"]["Value"]) for found in series] == [
        ([_A1], ["P-001"]),
        ([_A2], ["P-001"]),
    ]


def test_the_schema_is_read_once_and_a_replaced_one_applies_after_schema_seconds(data_api, clock) -> None:
    assert _studies("/studies?PatientID=P-002") == [_B]
    data_api.schemas["dicomweb"]["properties"]["PatientID"]["x-level"] = "series"

    clock[0] += record.SCHEMA_SECONDS - 1
    assert _studies("/studies?PatientID=P-002") == [_B]
    clock[0] += 1
    refused = _get("/studies?PatientID=P-002")

    assert (refused.status_code, refused.json()["detail"]) == (400, "Unsupported query parameter 'PatientID'")
    assert len(data_api.schema_reads) == 2


def test_a_schema_registered_after_a_search_found_none_applies_after_schema_seconds(data_api, clock) -> None:
    registered = data_api.schemas.pop("dicomweb")
    assert _get("/studies").status_code == 204
    data_api.schemas["dicomweb"] = registered

    clock[0] += record.SCHEMA_SECONDS - 1
    assert _get("/studies").status_code == 204
    clock[0] += 1
    assert _studies("/studies") == _ALL_STUDIES


@pytest.mark.parametrize(
    "change, detail",
    [
        ({"PatientID": {"type": "string"}}, "the dicomweb schema names no level of PatientID"),
        ({"PatientID": {"type": "string", "x-level": "patient"}}, "the dicomweb schema names no level of PatientID"),
        ({"Shoe": {"type": "string", "x-level": "study"}}, "'Shoe' is not a keyword of the DICOM dictionary"),
        (
            {"ReferencedImageSequence": {"type": "array", "x-level": "series"}},
            "ReferencedImageSequence has value representation SQ, which the search record cannot hold",
        ),
        ({"Modality": {"type": "string", "x-level": "study"}}, "the dicomweb schema has no series attribute Modality"),
        ({"StudyInstanceUID": None}, "the dicomweb schema has no study attribute StudyInstanceUID"),
    ],
    ids=["no-level", "unknown-level", "no-keyword", "sequence", "core-at-another-level", "no-core"],
)
def test_a_schema_the_search_cannot_read_is_502_and_read_again_next_time(data_api, change, detail) -> None:
    properties = data_api.schemas["dicomweb"]["properties"]
    for keyword, schema in change.items():
        if schema is None:
            del properties[keyword]
        else:
            properties[keyword] = schema

    answers = [_get("/studies"), _get("/series")]

    assert [(answer.status_code, answer.json()["detail"]) for answer in answers] == [
        (502, f"Unusable answer of data-api: {detail}")
    ] * 2
    assert len(data_api.schema_reads) == 2 and data_api.requests == []
