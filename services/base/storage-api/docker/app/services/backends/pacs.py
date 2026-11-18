from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from io import BytesIO
from typing import BinaryIO, Iterable, Iterator, List, Optional, Tuple

from app.config import get_settings
from app.models import PacsCoordinate

from .base import StorageBackend, StorageError

logger = logging.getLogger(__name__)

_TIMEOUT = 300
_QIDO_PAGE = 5000  # instances requested per QIDO page
_MAX_STOW_BYTES = 256 << 20  # STOW-RS builds its body in memory


@contextmanager
def _translate_http_errors() -> Iterator[None]:
    """Map a failed DICOMweb request to a :class:`StorageError`: a 4xx keeps its
    status, an invalid endpoint URL is a 400, a 5xx, an unparsable answer or an
    unreachable endpoint becomes a 502.
    """
    import requests
    from requests.exceptions import InvalidSchema, InvalidURL, MissingSchema

    try:
        yield
    except requests.HTTPError as exc:
        status = exc.response.status_code
        raise StorageError(status if status < 500 else 502, f"DICOMweb request failed with HTTP {status}") from exc
    except requests.JSONDecodeError as exc:
        raise StorageError(502, "DICOMweb endpoint answered with invalid JSON") from exc
    except (MissingSchema, InvalidSchema, InvalidURL) as exc:
        raise StorageError(400, "Invalid DICOMweb endpoint URL") from exc
    except requests.RequestException as exc:
        raise StorageError(502, "DICOMweb endpoint unreachable") from exc


def _list_instance_uids(session, series_url: str, headers: dict) -> List[str]:
    """Page QIDO ``/instances`` until exhausted, returning every SOPInstanceUID.

    ``offset`` advances by the count actually returned, so a server-side result
    cap (dcm4chee ``QidoMaxNumberOfResults``, unlimited in Kaapana's own config)
    can truncate a page but never the series. A missing SOPInstanceUID is a loud
    failure, never a silent skip.
    """
    uids: List[str] = []
    seen: set = set()
    offset = 0
    while True:
        qido = session.get(
            f"{series_url}/instances",
            headers=headers,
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
            if sop_uid not in seen:
                seen.add(sop_uid)
                uids.append(sop_uid)
                added += 1
        offset += len(page)
        if added == 0:  # server ignored offset / only returned dups — stop, no loop
            break
    return uids


def _retrieve_instance(session, url: str, headers: dict) -> bytes:
    """WADO-RS one instance; only its bytes leave this frame, so the raw
    multipart response is freed before the caller yields."""
    from requests_toolbelt.multipart import decoder

    response = session.get(url, headers=headers, timeout=_TIMEOUT)
    response.raise_for_status()
    try:
        return decoder.MultipartDecoder.from_response(response).parts[0].content
    except (decoder.NonMultipartContentTypeException, decoder.ImproperBodyPartContentException, IndexError) as exc:
        raise StorageError(502, "WADO-RS response is not a DICOM multipart") from exc


class PacsBackend(StorageBackend):
    """Fetch a DICOM series from a DICOMweb endpoint via WADO-RS.

    Ported (intentionally, to keep storage-api standalone) from the DICOMweb
    download logic in ``kaapanapy.helper.HelperDcmWeb``. The caller's access
    token is forwarded as a bearer so the dicom-web-filter enforces project
    scoping. Heavy deps are imported lazily so the registry imports without
    pydicom/requests installed.
    """

    store_type = "pacs"

    def fetch(
        self, coordinate: PacsCoordinate, access_token: Optional[str]
    ) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        """Fetch a series one instance at a time (QIDO listing, then WADO-RS per instance).

        Bounds memory to a single instance instead of buffering the whole series
        multipart: ``requests_toolbelt`` has no streaming decoder.
        """
        import requests

        if not coordinate.series_uid:
            raise ValueError("PACS download requires a series_uid")

        if not access_token:
            raise StorageError(401, "Missing access token")

        base = (coordinate.pacs_id or get_settings().dicom_wadors_endpoint).rstrip("/")
        headers = {"Authorization": f"Bearer {access_token}", "x-forwarded-access-token": access_token}

        series_url = f"{base}/studies/{coordinate.study_uid}/series/{coordinate.series_uid}"

        with requests.Session() as session, _translate_http_errors():
            uids = _list_instance_uids(session, series_url, headers)
            if not uids:
                # The dicom-web-filter answers 204 for a series outside the caller's
                # project, so "no instances" is never a successful download.
                raise StorageError(404, f"No instances visible in series {coordinate.series_uid}")
            for sop_uid in uids:
                content = _retrieve_instance(session, f"{series_url}/instances/{sop_uid}", headers)
                yield f"{sop_uid}.dcm", len(content), iter([content])

    def store(
        self,
        target,
        files: Iterable[Tuple[str, BinaryIO]],
        access_token: Optional[str],
    ) -> List[PacsCoordinate]:
        """STOW-RS the DICOM instances and return one coordinate per series.

        Builds a ``multipart/related; type="application/dicom"`` body (the
        STOW-RS contract) and POSTs to ``{base}/studies``. The Study/Series UIDs
        are read from the instances so the returned coordinates resolve on a
        later WADO-RS fetch.
        """
        import pydicom
        import requests
        from pydicom.errors import InvalidDicomError

        if not access_token:
            raise StorageError(401, "Missing access token")

        base = (target.pacs_id or get_settings().dicom_stowrs_endpoint).rstrip("/")

        boundary = uuid.uuid4().hex
        body_parts: List[bytes] = []

        series: "dict[Tuple[str, str], None]" = {}
        budget = _MAX_STOW_BYTES
        for filename, reader in files:
            content = reader.read(budget + 1)
            budget -= len(content)
            if budget < 0:
                raise StorageError(413, f"PACS uploads are buffered and limited to {_MAX_STOW_BYTES} bytes")
            try:
                ds = pydicom.dcmread(BytesIO(content), stop_before_pixels=True)
            except InvalidDicomError:
                ds = None
            study_uid = getattr(ds, "StudyInstanceUID", None)
            series_uid = getattr(ds, "SeriesInstanceUID", None)
            if not (study_uid and series_uid):
                raise ValueError(f"{filename}: not a DICOM instance with Study/Series Instance UID")
            series.setdefault((str(study_uid), str(series_uid)))
            body_parts.append(
                (f"--{boundary}\r\nContent-Type: application/dicom\r\nContent-Length: {len(content)}\r\n\r\n").encode()
                + content
                + b"\r\n"
            )
        if not body_parts:
            return []

        body = b"".join(body_parts) + f"--{boundary}--\r\n".encode()
        headers = {
            "Content-Type": (f'multipart/related; type="application/dicom"; boundary={boundary}'),
            "Accept": "application/dicom+json",
            "Authorization": f"Bearer {access_token}",
            "x-forwarded-access-token": access_token,
        }

        with _translate_http_errors():
            response = requests.post(f"{base}/studies", data=body, headers=headers, timeout=_TIMEOUT)
            response.raise_for_status()

        return [
            PacsCoordinate(
                pacs_id=target.pacs_id or "",
                study_uid=study_uid,
                series_uid=series_uid,
            )
            for (study_uid, series_uid) in series
        ]
