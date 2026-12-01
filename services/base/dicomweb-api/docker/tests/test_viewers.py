"""The search requests OHIF and SLIM send, and SLIM's request for a slide's label and overview images, as they send
them: none may be refused, and each answer must carry what the viewer reads. Their query strings are
``key=encodeURIComponent(value)``."""

import re
from urllib.parse import quote

import httpx
import pytest
import tokens
from app.main import app
from conftest import PROJECT, dicomweb_schema, instance, search_entity, search_record
from fastapi.testclient import TestClient

_O, _PRIOR, _S = "2.25.1", "2.25.2", "2.25.3"
_PATIENT = {"PatientName": "Doe^Jane", "PatientID": "MRN123", "PatientBirthDate": "19700101", "PatientSex": "F"}
_STUDY_O = {
    **_PATIENT,
    "StudyDate": "20240615",
    "StudyTime": "093000",
    "AccessionNumber": "XA1Y",
    "StudyDescription": "CT Thorax",
    "StudyID": "S-1",
    "ReferringPhysicianName": "Who^Doctor",
}
_STUDY_PRIOR = {**_PATIENT, "StudyDate": "20200101", "AccessionNumber": "PRIOR1", "StudyDescription": "CT Abdomen"}
_STUDY_S = {
    "StudyDate": "20230101",
    "PatientName": "Slide^Patient",
    "PatientID": "SLIM-1",
    "AccessionNumber": "ACC-SM",
    "StudyID": "SM1",
}
_RECORDS = {
    "O CT": search_record(
        _O,
        f"{_O}.1",
        "CT",
        120,
        SeriesNumber=1,
        SeriesDescription="Lung",
        SeriesDate="20240615",
        SeriesTime="093100",
        **_STUDY_O,
    ),
    "O MR": search_record(_O, f"{_O}.2", "MR", 30, SeriesNumber=2, SeriesDescription="T1", **_STUDY_O),
    "Prior CT": search_record(_PRIOR, f"{_PRIOR}.1", "CT", 80, SeriesNumber=1, **_STUDY_PRIOR),
    **{
        f"S {modality}": search_record(_S, f"{_S}.{n}", modality, 1, SeriesNumber=n, **_STUDY_S)
        for n, modality in enumerate(["SM", "ANN", "SEG", "PR", "SR"], start=1)
    },
}
_HEADERS = {**tokens.headers(tokens.token(read=[PROJECT])), "Accept": "application/dicom+json"}
_OHIF_STUDY_READS = [
    "0020000D",
    "00080020",
    "00080030",
    "00080050",
    "00100020",
    "00100010",
    "00100030",
    "00201208",
    "00081030",
    "00080061",
    "00080090",
]
_OHIF_SERIES_READS = ["0020000D", "0020000E", "00080060", "00200011", "00080021", "00201209", "0008103E"]
_OHIF_ALWAYS = [
    ("limit", "101"),
    ("offset", "0"),
    ("fuzzymatching", "true"),
    ("includefield", "00081030,00080060,00080090,00100030"),
]


@pytest.fixture(autouse=True)
def world(data_api, storage_api) -> dict:
    data_api.schemas["dicomweb"] = dicomweb_schema()
    entities = {name: search_entity(data) for name, data in _RECORDS.items()}
    data_api.entities = list(entities.values())
    storage_api.series_instances = {
        entities["S PR"]["id"]: [instance("2.25.3.4.1", 1)],
        entities["S SR"]["id"]: [instance("2.25.3.5.1", 1), instance("2.25.3.5.2", 2)],
    }
    return entities


def _query(*pairs) -> str:
    # What encodeURIComponent leaves as it is.
    unreserved = "-_.!~*'()"
    return "&".join(f"{key}={quote(value, safe=unreserved)}" for key, value in pairs)


def _get(path: str, *pairs) -> list:
    """The answer to the request as the viewer sends it, [] for a 204, after checking it is DICOM JSON keyed by
    upper-case tags."""
    response = TestClient(app).get(f"{path}?{_query(*pairs)}" if pairs else path, headers=_HEADERS)
    if response.status_code == 204:
        assert response.content == b""
        return []
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/dicom+json"
    answer = response.json()
    assert answer and all(re.fullmatch(r"[0-9A-F]{8}", tag) for dataset in answer for tag in dataset)
    return answer


def _uids(answer: list, tag: str) -> list:
    return [dataset[tag]["Value"][0] for dataset in answer]


@pytest.mark.parametrize(
    "filters, studies",
    [
        ([("PatientName", "*doe*")], [_O, _PRIOR]),
        ([("00100020", "*123*")], [_O, _PRIOR]),
        ([("AccessionNumber", "*A1*")], [_O]),
        ([("StudyDescription", "*thorax*")], [_O]),
        ([("ModalitiesInStudy", "CT,MR")], [_O, _PRIOR]),
        ([("StudyDate", "20240101-20241231")], [_O]),
        (
            [
                ("PatientName", "*doe*"),
                ("00100020", "*123*"),
                ("AccessionNumber", "*A1*"),
                ("StudyDescription", "*thorax*"),
                ("ModalitiesInStudy", "CT,MR"),
                ("StudyDate", "20240101-20241231"),
            ],
            [_O],
        ),
        ([], [_O, _S, _PRIOR]),
    ],
)
def test_ohif_study_list(filters, studies) -> None:
    # OHIF puts the date range last.
    dates = [pair for pair in filters if pair[0] == "StudyDate"]
    answer = _get("/studies", *(pair for pair in filters if pair not in dates), *_OHIF_ALWAYS, *dates)

    assert _uids(answer, "0020000D") == studies
    assert all(tag in dataset for dataset in answer for tag in _OHIF_STUDY_READS)
    o = answer[0]
    assert (o["00201208"], o["00080061"], o["00100010"]) == (
        {"vr": "IS", "Value": [150]},
        {"vr": "CS", "Value": ["CT", "MR"]},
        {"vr": "PN", "Value": [{"Alphabetic": "Doe^Jane"}]},
    )


@pytest.mark.parametrize("uids, studies", [([_O], [_O]), ([_S], [_S]), ([_PRIOR, _O, _S], [_O, _S, _PRIOR])])
def test_ohif_open_study_check(uids, studies) -> None:
    answer = _get("/studies", *_OHIF_ALWAYS, ("StudyInstanceUID", "\\".join(uids)))

    assert _uids(answer, "0020000D") == studies


def test_ohif_prior_studies() -> None:
    answer = _get("/studies", ("00100020", "MRN123"), *_OHIF_ALWAYS)

    assert _uids(answer, "0020000D") == [_O, _PRIOR]


@pytest.mark.parametrize(
    "pairs, series",
    [
        ([("includefield", "0008103E,00080021")], [f"{_O}.1", f"{_O}.2"]),
        ([("includefield", "00080021,00080031,0008103E,00200011")], [f"{_O}.1", f"{_O}.2"]),
        ([("includefield", "00080021,00080031,0008103E,00200011"), ("SeriesInstanceUID", f"{_O}.2")], [f"{_O}.2"]),
    ],
)
def test_ohif_series_of_a_study(pairs, series) -> None:
    answer = _get(f"/studies/{_O}/series", *pairs)

    assert _uids(answer, "0020000E") == series
    assert all(tag in dataset for dataset in answer for tag in _OHIF_SERIES_READS)


@pytest.mark.parametrize(
    "pairs, studies",
    [
        ([("ModalitiesInStudy", "SM")], [_S]),
        ([("ModalitiesInStudy", "SM"), ("offset", "0"), ("limit", "20"), ("fuzzymatching", "true")], [_S]),
        ([("ModalitiesInStudy", "SM"), ("offset", "20"), ("limit", "20"), ("fuzzymatching", "true")], []),
        *(
            ([("ModalitiesInStudy", "SM"), ("offset", "0"), ("limit", "20"), ("fuzzymatching", "true"), filter_], [_S])
            for filter_ in [
                ("AccessionNumber", "ACC-SM"),
                ("StudyID", "SM1"),
                ("PatientID", "SLIM-1"),
                ("PatientName", "Slide^Patient"),
            ]
        ),
        ([("ModalitiesInStudy", "SM"), ("offset", "0"), ("limit", "20"), ("PatientID", "MRN123")], []),
    ],
)
def test_slim_study_list(pairs, studies) -> None:
    assert _uids(_get("/studies", *pairs), "0020000D") == studies


def test_slim_opens_a_study_by_its_slide_series() -> None:
    assert _uids(_get("/series", ("Modality", "SM"), ("StudyInstanceUID", _S)), "0020000E") == [f"{_S}.1"]


@pytest.mark.parametrize("modality, instances", [("PR", ["2.25.3.4.1"]), ("SR", ["2.25.3.5.1", "2.25.3.5.2"])])
def test_slim_instances_of_a_modality_in_a_study(storage_api, world, modality, instances) -> None:
    answer = _get(f"/studies/{_S}/instances", ("Modality", modality))

    assert _uids(answer, "00080018") == instances
    assert [request.url.path.split("/")[3] for request in storage_api.requests] == [world[f"S {modality}"]["id"]]


@pytest.mark.parametrize("modality, series", [("ANN", [f"{_S}.2"]), ("SEG", [f"{_S}.3"]), ("OT", [])])
def test_slim_series_of_a_modality_in_a_study(modality, series) -> None:
    assert _uids(_get(f"/studies/{_S}/series", ("Modality", modality)), "0020000E") == series


def test_slim_label_and_overview_images(storage_api, world) -> None:
    png = b"\x89PNG\r\n\x1a\n"

    def handle(request: httpx.Request) -> httpx.Response:
        storage_api.requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png)

    storage_api.handle = handle

    # SLIM's only way to load them: no parameters, PNG.
    response = TestClient(app).get(
        f"/studies/{_S}/series/{_S}.1/instances/{_S}.1.2/rendered", headers={**_HEADERS, "Accept": "image/png"}
    )

    assert (response.status_code, response.headers["content-type"], response.content) == (200, "image/png", png)
    [request] = storage_api.requests
    assert (request.url.path, request.url.query, request.headers["accept"]) == (
        f"/v1/entities/{world['S SM']['id']}/dicom/instances/{_S}.1.2/rendered",
        b"",
        "image/png",
    )
