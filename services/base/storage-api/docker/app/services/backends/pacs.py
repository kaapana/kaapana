from __future__ import annotations

import logging
import re
import uuid
from contextlib import contextmanager
from io import BytesIO
from typing import BinaryIO, Iterable, Iterator, List, Literal, Optional, Tuple

from app.models import UID_PATTERN, PacsLocator

from .base import StorageBackend, StorageError

logger = logging.getLogger(__name__)

_TIMEOUT = 300
_QIDO_PAGE = 5000  # instances requested per QIDO page
_UID = re.compile(UID_PATTERN)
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
    """Page QIDO ``/instances`` until exhausted, returning every SOPInstanceUID.

    ``offset`` advances by the count actually returned, so a server-side result
    cap (dcm4chee ``QidoMaxNumberOfResults``, unlimited in Kaapana's own config)
    can truncate a page but never the series. A missing or malformed
    SOPInstanceUID is a loud failure, never a silent skip.
    """
    uids: List[str] = []
    seen: set = set()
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
            if sop_uid not in seen:
                seen.add(sop_uid)
                uids.append(sop_uid)
                added += 1
        offset += len(page)
        if added == 0:  # server ignored offset / only returned dups — stop, no loop
            break
    return uids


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


class PacsBackend(StorageBackend):
    """Fetch a DICOM series from the store's DICOMweb endpoint via WADO-RS, store one via STOW-RS.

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
