"""The requests of kaapana_client's ``HelperDcmWeb`` that read one series, answered as the helper reads them: it is
to be pointed at this service unchanged."""

from io import BytesIO

import httpx
import pydicom
import pytest
import tokens
from app.main import app
from conftest import ENTITY, MULTIPART, PROJECT, SERIES, STUDY, UNTRUSTED, series_entity
from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian
from requests_toolbelt.multipart.decoder import MultipartDecoder

_TOKEN = tokens.token(read=[PROJECT])
# A requests.Session's own headers and the helper's, no Project header.
_HELPER = {
    "User-Agent": "python-requests/2.33.0",
    "Accept-Encoding": "gzip, deflate",
    "Accept": "*/*",
    "Connection": "keep-alive",
    "Authorization": f"Bearer {_TOKEN}",
    "x-forwarded-access-token": _TOKEN,
}
_SERIES_URL = f"/studies/{STUDY}/series/{SERIES}"


def _dicom_file(sop_uid: str, number: int) -> bytes:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CTImageStorage
    meta.MediaStorageSOPInstanceUID = sop_uid
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset = Dataset()
    dataset.file_meta = meta
    dataset.SOPClassUID = CTImageStorage
    dataset.SOPInstanceUID = sop_uid
    dataset.StudyInstanceUID = STUDY
    dataset.SeriesInstanceUID = SERIES
    dataset.InstanceNumber = number
    written = BytesIO()
    dataset.save_as(written, enforce_file_format=True)
    return written.getvalue()


@pytest.fixture(autouse=True)
def series(data_api, storage_api) -> None:
    """The series' entity, and a storage-api that retrieves it as a PACS answers: a multipart of DICOM files."""
    data_api.entities = [series_entity()]
    files = [_dicom_file(uid, number) for number, uid in enumerate(("1.2.3.1", "1.2.3.2"), 1)]
    body = b"".join(b"--fake-boundary\r\nContent-Type: application/dicom\r\n\r\n" + file + b"\r\n" for file in files)
    handle = storage_api.handle

    def retrieve_series(request: httpx.Request) -> httpx.Response:
        if request.url.path != f"/v1/entities/{ENTITY}/dicom":
            return handle(request)
        storage_api.requests.append(request)
        headers = {"Content-Type": MULTIPART, **UNTRUSTED}
        return httpx.Response(200, headers=headers, content=body + b"--fake-boundary--\r\n")

    storage_api.handle = retrieve_series


def _object_uid_list(response: httpx.Response) -> list:
    """As ``__get_object_uid_list`` reads a 200."""
    return [
        (
            entry["0020000D"]["Value"][0],
            entry["00080018"]["Value"][0],
            entry.get("00280008", {}).get("Value", [None])[0],
        )
        for entry in response.json()
    ]


def test_the_instance_list_has_what_the_helper_reads() -> None:
    response = TestClient(app).get(f"{_SERIES_URL}/instances", headers=_HELPER)

    assert response.status_code == 200
    assert _object_uid_list(response) == [(STUDY, "1.2.3.1", None), (STUDY, "1.2.3.2", None)]


@pytest.mark.parametrize(
    "url, number, status, found",
    [
        (_SERIES_URL, 2, 200, ["1.2.3.2"]),
        (_SERIES_URL, 7, 204, None),
        (f"/studies/{STUDY}/series/1.2.9", 1, 404, None),
    ],
    ids=["match", "none", "unknown-series"],
)
def test_an_instance_search_by_number_answers_as_the_helper_tells_found_none_and_unknown(
    url, number, status, found
) -> None:
    response = TestClient(app).get(f"{url}/instances", params={"InstanceNumber": number}, headers=_HELPER)

    assert response.status_code == status
    if found is not None:
        assert [entry["00080018"]["Value"][0] for entry in response.json()] == found


def test_a_series_download_decodes_into_the_dicom_files_of_the_series(storage_api) -> None:
    response = TestClient(app).get(_SERIES_URL, headers=_HELPER)

    assert response.status_code == 200
    assert storage_api.requests[-1].headers["accept"] == "*/*"
    parts = MultipartDecoder(response.content, response.headers["content-type"]).parts
    assert [pydicom.dcmread(BytesIO(part.content)).SOPInstanceUID for part in parts] == ["1.2.3.1", "1.2.3.2"]
