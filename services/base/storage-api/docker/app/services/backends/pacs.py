from __future__ import annotations

import logging
import re
import uuid
from contextlib import contextmanager
from io import BytesIO
from typing import BinaryIO, Dict, Iterable, Iterator, List, Literal, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from app.models import BULKDATA_PATH_PATTERN, FRAMES_PATTERN, SOP_UID_PATTERN, UID_PATTERN, PacsLocator

from .base import DicomReader, StorageBackend, StorageError, dicom_json

logger = logging.getLogger(__name__)


class _Instance(NamedTuple):
    locator: PacsLocator
    sop_uid: str


_TIMEOUT = 300
_QIDO_PAGE = 5000  # instances requested per QIDO page
_UID = re.compile(UID_PATTERN)
_SOP_UID = re.compile(SOP_UID_PATTERN)
_FRAMES = re.compile(FRAMES_PATTERN)
_BULKDATA_PATH = re.compile(BULKDATA_PATH_PATTERN)
_RETRIEVE_URL = "00081190"
_CHUNK_SIZE = 1 << 20  # bytes of an instance read and sent at a time
_HEADER_STEP = 64 << 10  # the first read of an instance; each further read doubles what is buffered
_MAX_HEADER_BYTES = 16 << 20  # a file whose SeriesInstanceUID lies further in is refused
_SERIES_UID_TAG = 0x0020000E


@contextmanager
def _translate_http_errors() -> Iterator[None]:
    """Map a failed DICOMweb request, an unparsable answer or an unreachable endpoint to a 502 :class:`StorageError`.

    storage-api reaches the PACS with its own access, so even a 4xx (a misconfigured or secured endpoint) is no
    fault of the caller's request.
    """
    import requests

    try:
        yield
    except requests.HTTPError as exc:
        raise StorageError(502, f"DICOMweb request failed with HTTP {exc.response.status_code}") from exc
    except requests.JSONDecodeError as exc:
        raise StorageError(502, "DICOMweb endpoint answered with invalid JSON") from exc
    except requests.RequestException as exc:
        raise StorageError(502, "DICOMweb endpoint unreachable") from exc


def _list_instance_uids(session, series_url: str) -> List[str]:
    return list(_list_instances(session, series_url))


def _list_instances(session, series_url: str) -> Dict[str, dict]:
    """Page QIDO ``/instances`` until exhausted, returning each instance's entry by its SOPInstanceUID.

    ``offset`` advances by the count actually returned, so a server-side result
    cap (dcm4chee ``QidoMaxNumberOfResults``, unlimited in Kaapana's own config)
    can truncate a page but never the series. A missing or malformed
    SOPInstanceUID is a loud failure, never a silent skip.
    """
    instances: Dict[str, dict] = {}
    offset = 0
    while True:
        qido = session.get(
            f"{series_url}/instances",
            params={"limit": _QIDO_PAGE, "offset": offset},
            timeout=_TIMEOUT,
        )
        if qido.status_code == 204:
            break
        qido.raise_for_status()
        page = qido.json()
        if not page:
            break
        added = 0
        for entry in page:
            try:
                sop_uid = entry["00080018"]["Value"][0]  # SOPInstanceUID
            except (KeyError, IndexError, TypeError) as exc:
                raise StorageError(502, "QIDO listing has an entry without a SOPInstanceUID") from exc
            if not isinstance(sop_uid, str) or not _UID.fullmatch(sop_uid):
                raise StorageError(502, "QIDO listing has an invalid SOPInstanceUID")
            if sop_uid not in instances:
                instances[sop_uid] = entry
                added += 1
        offset += len(page)
        if added == 0:  # server ignored offset / only returned dups — stop, no loop
            break
    return instances


def _retrieve_instance(session, url: str) -> bytes:
    """WADO-RS one instance; only its bytes leave this frame, so the raw
    multipart response is freed before the caller yields."""
    from requests_toolbelt.multipart import decoder

    response = session.get(url, timeout=_TIMEOUT)
    if response.status_code == 404:  # the listing on the same endpoint just named it: the instance is gone since
        raise StorageError(404, f"Instance {url.rsplit('/', 1)[-1]} is no longer in the PACS")
    response.raise_for_status()
    try:
        return decoder.MultipartDecoder.from_response(response).parts[0].content
    except (decoder.NonMultipartContentTypeException, decoder.ImproperBodyPartContentException, IndexError) as exc:
        raise StorageError(502, "WADO-RS response is not a DICOM multipart") from exc


def _below_series(url: object, instances_path: str) -> Optional[str]:
    """``url`` relative to the series if it names one of its instances, their metadata, frames or bulk data, else
    None.

    The host and base path are not compared: dcm4chee remaps them to the platform's (``dcmRemapRetrieveURL``).
    """
    if not isinstance(url, str):
        return None
    try:
        split = urlsplit(url)
    except ValueError:  # e.g. an unclosed IPv6 host, which a stored header can carry
        return None
    _, found, rest = split.path.partition(instances_path)
    sop_uid, below, resource = rest.partition("/")
    kind, _, value = resource.partition("/")
    named = (
        not below
        or resource == "metadata"
        or (kind == "frames" and _FRAMES.fullmatch(value))
        or (kind == "bulkdata" and _BULKDATA_PATH.fullmatch(value))
    )
    if not found or split.query or split.fragment or not _SOP_UID.fullmatch(sop_uid) or not named:
        return None
    return f"instances/{rest}"


def _relative_urls(datasets: list, instances_path: str, prefix: str) -> list:
    """``datasets`` with each BulkDataURI and RetrieveURL made relative to the series and put after ``prefix``; one
    that names nothing the DICOM routes serve is dropped, so that no answer gives the PACS address away."""
    for dataset in datasets:
        for tag, attribute in dataset.items():
            if "BulkDataURI" in attribute:
                relative = _below_series(attribute.pop("BulkDataURI"), instances_path)
                if relative is not None:
                    attribute["BulkDataURI"] = prefix + relative
            elif tag == _RETRIEVE_URL and "Value" in attribute:
                kept = [
                    prefix + relative
                    for url in attribute.pop("Value")
                    if (relative := _below_series(url, instances_path))
                ]
                if kept:
                    attribute["Value"] = kept
            elif attribute.get("vr") == "SQ":
                _relative_urls(attribute.get("Value", []), instances_path, prefix)
    return datasets


class _ResponseChunks:
    """The body of a streamed answer; closing it releases the connection, also before its first chunk is read."""

    def __init__(self, session, response) -> None:
        self._session, self._response = session, response
        self._chunks = response.iter_content(_CHUNK_SIZE)

    def __iter__(self) -> "_ResponseChunks":
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._chunks)
        except StopIteration:
            self.close()
            raise

    def close(self) -> None:
        self._response.close()
        self._session.close()


def _stream(url: str, accept: Optional[str], missing: str) -> Tuple[str, Iterator[bytes]]:
    """GET ``url`` with the caller's ``accept`` and hand out its body as it arrives.

    404 (``missing``) and 406 keep their status; every other answer but 200, a 206 for a partly unavailable series
    included, is a 502.
    """
    import requests

    headers = None if accept is None else {"Accept": accept}
    session = requests.Session()
    try:
        with _translate_http_errors():
            response = session.get(url, headers=headers, stream=True, timeout=_TIMEOUT)
    except BaseException:
        session.close()
        raise
    if response.status_code != 200:
        response.close()
        session.close()
        if response.status_code == 404:
            raise StorageError(404, missing)
        if response.status_code == 406:
            raise StorageError(406, f"The PACS answers in none of the media types of Accept: {accept}")
        raise StorageError(502, f"DICOMweb request failed with HTTP {response.status_code}")
    return response.headers.get("Content-Type", "application/octet-stream"), _ResponseChunks(session, response)


def _parse_header(head: bytes) -> Tuple[Optional[object], bool]:
    """The dataset in ``head`` up to its SeriesInstanceUID, None if pydicom cannot read it, and whether ``head``
    runs past that UID, so that the UIDs read are complete."""
    from pydicom.filereader import read_partial

    past: list = []

    def past_series_uid(tag, vr, length) -> bool:
        if tag > _SERIES_UID_TAG:
            past.append(tag)
        return bool(past)

    try:
        return read_partial(BytesIO(head), stop_when=past_series_uid), bool(past)
    except Exception:  # what pydicom raises for a file that is cut off or no DICOM
        return None, False


def _read_series(filename: str, reader: BinaryIO) -> Tuple[bytes, Tuple[str, str]]:
    """The bytes read from the start of ``reader`` to past the SeriesInstanceUID, and the study and series UIDs.

    422 unless the file is a DICOM file (Part 10) with both UIDs within ``_MAX_HEADER_BYTES``.
    """
    refused = StorageError(422, f"{filename} is no DICOM file with a study and a series instance UID")
    head = b""
    while True:
        size = max(len(head), _HEADER_STEP)
        chunk = reader.read(size)
        head += chunk
        dataset, past = _parse_header(head)
        if past or len(chunk) < size:
            break
        if len(head) >= _MAX_HEADER_BYTES or (dataset is None and len(head) >= 132 and head[128:132] != b"DICM"):
            raise refused
    uids = tuple(str(getattr(dataset, name, "") or "") for name in ("StudyInstanceUID", "SeriesInstanceUID"))
    if not all(_UID.fullmatch(uid) for uid in uids):
        raise refused
    return head, uids


def _failure_reason(response) -> Optional[int]:
    """The FailureReason a STOW-RS answer gives its first failed instance, None if it gives none."""
    try:
        return response.json()["00081198"]["Value"][0]["00081197"]["Value"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def _stow(session, studies_url: str, filename: str, head: bytes, reader: BinaryIO) -> None:
    """STOW-RS one instance: ``head`` and the rest of ``reader``, sent as they are read."""
    boundary = uuid.uuid4().hex

    def body() -> Iterator[bytes]:
        yield f"--{boundary}\r\nContent-Type: application/dicom\r\n\r\n".encode() + head
        while chunk := reader.read(_CHUNK_SIZE):
            yield chunk
        yield f"\r\n--{boundary}--\r\n".encode()

    headers = {
        "Content-Type": f'multipart/related; type="application/dicom"; boundary={boundary}',
        "Accept": "application/dicom+json",
    }
    with _translate_http_errors():
        # Not followed: requests would repeat the POST as a GET at the new location and take its 200 as stored.
        response = session.post(studies_url, data=body(), headers=headers, timeout=_TIMEOUT, allow_redirects=False)
        reason = _failure_reason(response)
        # 202: stored with warnings, unless the answer lists the instance as failed.
        if response.status_code == 409 or (response.status_code == 202 and reason is not None):
            detail = f"The PACS refused {filename}" + ("" if reason is None else f" (failure reason 0x{reason:04X})")
            raise StorageError(409, detail)
    if response.status_code not in (200, 202):
        raise StorageError(502, f"DICOMweb STOW-RS answered HTTP {response.status_code}")


class PacsBackend(StorageBackend, DicomReader):
    """Fetch a DICOM series from the store's DICOMweb endpoint via WADO-RS, store one via STOW-RS, and pass the
    DICOMweb reads below the series on to that endpoint.

    Ported (intentionally, to keep storage-api standalone) from the DICOMweb
    download logic in ``kaapanapy.helper.HelperDcmWeb``. No credentials are sent:
    the in-cluster dcm4chee runs unsecured behind a NetworkPolicy that admits
    storage-api. Heavy deps are imported lazily so the registry imports without
    requests or pydicom installed.
    """

    locator_model = PacsLocator

    def _series_url(self, locator: PacsLocator) -> str:
        base = str(self.config.dicomweb_url).rstrip("/")
        return f"{base}/studies/{locator.study_uid}/series/{locator.series_uid}"

    def fetch(self, locator: PacsLocator) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        """Fetch a series one instance at a time (QIDO listing, then WADO-RS per instance).

        Bounds memory to a single instance instead of buffering the whole series
        multipart: ``requests_toolbelt`` has no streaming decoder.
        """
        import requests

        series_url = self._series_url(locator)

        with requests.Session() as session, _translate_http_errors():
            uids = _list_instance_uids(session, series_url)
            if not uids:
                raise StorageError(404, f"No instances in series {locator.series_uid}")
            for sop_uid in uids:
                content = _retrieve_instance(session, f"{series_url}/instances/{sop_uid}")
                yield f"{sop_uid}.dcm", len(content), iter([content])

    def list_files(self, locator: PacsLocator) -> List[Tuple[str, Optional[int]]]:
        """The series' instances from the QIDO listing alone, which gives no sizes."""
        import requests

        with requests.Session() as session, _translate_http_errors():
            return [(f"{uid}.dcm", None) for uid in _list_instance_uids(session, self._series_url(locator))]

    def open_file(self, locator: PacsLocator, relpath: str) -> Tuple[int, Iterator[bytes]]:
        """WADO-RS the instance ``<SOPInstanceUID>.dcm`` under the series' URL, which keeps it to the series."""
        import requests

        sop_uid = relpath.removesuffix(".dcm")
        if sop_uid == relpath or not _UID.fullmatch(sop_uid):
            raise StorageError(404, f"No file {relpath!r} in this location")
        with requests.Session() as session, _translate_http_errors():
            content = _retrieve_instance(session, f"{self._series_url(locator)}/instances/{sop_uid}")
        return len(content), iter([content])

    def _answer(self, datasets, locator: PacsLocator, prefix: str) -> List[bytes]:
        """``datasets`` with their URLs relative to the series after ``prefix``, each encoded in place, so that the
        parsed form of each is dropped as soon as it is encoded."""
        try:
            instances_path = f"/studies/{locator.study_uid}/series/{locator.series_uid}/instances/"
            datasets = _relative_urls(datasets, instances_path, prefix)
            for n, dataset in enumerate(datasets):
                datasets[n] = dicom_json(dataset)
        except (AttributeError, TypeError, ValueError) as exc:  # ValueError: a NaN, which JSON has no form for
            raise StorageError(502, "DICOMweb endpoint answered with invalid DICOM JSON") from exc
        return datasets

    def series(self, locator: PacsLocator) -> PacsLocator:
        return locator  # a PACS location names a series

    def instance(self, locator: PacsLocator, sop_uid: str) -> _Instance:
        return _Instance(locator, sop_uid)  # whether the series has it, the PACS answers when it is read

    def search_instances(self, locator: PacsLocator, prefix: str = "") -> List[bytes]:
        """The series' instance-level QIDO-RS answer, every page of it."""
        import requests

        with requests.Session() as session, _translate_http_errors():
            instances = list(_list_instances(session, self._series_url(locator)).values())
        if not instances:
            raise StorageError(404, f"No instances in series {locator.series_uid}")
        return self._answer(instances, locator, prefix)

    def _metadata(self, locator: PacsLocator, url: str, missing: str, prefix: str) -> List[bytes]:
        import requests

        with requests.Session() as session, _translate_http_errors():
            headers = {"Accept": "application/dicom+json"}
            response = session.get(url, headers=headers, timeout=_TIMEOUT)
            if response.status_code in (204, 404):
                raise StorageError(404, missing)
            if response.status_code != 200:
                raise StorageError(502, f"DICOMweb request failed with HTTP {response.status_code}")
            datasets = response.json()
        if datasets == []:
            raise StorageError(404, missing)
        return self._answer(datasets, locator, prefix)

    def retrieve_metadata(self, locator: PacsLocator, prefix: str = "") -> List[bytes]:
        url = f"{self._series_url(locator)}/metadata"
        return self._metadata(locator, url, f"No instances in series {locator.series_uid}", prefix)

    def retrieve_instance_metadata(self, instance: _Instance, prefix: str = "") -> List[bytes]:
        locator, sop_uid = instance
        url = f"{self._series_url(locator)}/instances/{sop_uid}/metadata"
        return self._metadata(locator, url, f"No instance {sop_uid} in series {locator.series_uid}", prefix)

    def retrieve_series(self, locator: PacsLocator, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        return _stream(self._series_url(locator), accept, f"No instances in series {locator.series_uid}")

    def retrieve_instance(self, instance: _Instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        locator, sop_uid = instance
        url = f"{self._series_url(locator)}/instances/{sop_uid}"
        return _stream(url, accept, f"No instance {sop_uid} in series {locator.series_uid}")

    def retrieve_frames(
        self, instance: _Instance, frames: List[int], accept: Optional[str]
    ) -> Tuple[str, Iterator[bytes]]:
        locator, sop_uid = instance
        numbers = ",".join(map(str, frames))
        url = f"{self._series_url(locator)}/instances/{sop_uid}/frames/{numbers}"
        return _stream(url, accept, f"No frames {numbers} of instance {sop_uid} in series {locator.series_uid}")

    def retrieve_bulkdata(self, instance: _Instance, path: str, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        locator, sop_uid = instance
        url = f"{self._series_url(locator)}/instances/{sop_uid}/bulkdata/{path}"
        return _stream(url, accept, f"No bulk data {path} of instance {sop_uid} in series {locator.series_uid}")

    def retrieve_rendered(self, instance: _Instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        locator, sop_uid = instance
        url = f"{self._series_url(locator)}/instances/{sop_uid}/rendered"
        return _stream(url, accept, f"No instance {sop_uid} in series {locator.series_uid}")

    def store(
        self,
        prefix: Optional[str],
        unit: Literal["folder"],
        immutable: bool,
        files: Iterable[Tuple[str, BinaryIO]],
    ) -> PacsLocator:
        """STOW-RS each file as one instance of a single series; return that series' location.

        Only the start of a file, up to its SeriesInstanceUID, is buffered: the series is checked before any of the
        file is sent.
        """
        import requests

        studies_url = f"{str(self.config.dicomweb_url).rstrip('/')}/studies"
        series: Optional[Tuple[str, str]] = None
        with requests.Session() as session:
            for filename, reader in files:
                head, uids = _read_series(filename, reader)
                if series is None:
                    series = uids
                elif uids != series:
                    raise StorageError(422, f"{filename} is not in the series of the upload's first file, {series[1]}")
                _stow(session, studies_url, filename, head, reader)
        # The endpoint refuses a body without files, so there is a series.
        return PacsLocator(study_uid=series[0], series_uid=series[1])
