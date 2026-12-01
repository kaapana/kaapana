from __future__ import annotations

import json
from typing import BinaryIO, Dict, Iterable, Iterator, List, Optional, Protocol, Tuple, Type

from pydantic import BaseModel


class StorageError(Exception):
    """A backend operation failed with a status the API can map directly.

    Backends raise this for every expected store failure: a 4xx the caller can
    act on, or 502 when the store itself failed. ``status_code`` is the HTTP
    status to surface; ``detail`` is the client-facing message; ``headers`` go
    with the answer, such as a 503's ``Retry-After``.
    """

    def __init__(self, status_code: int, detail: str, headers: Optional[Dict[str, str]] = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


class StorageBackend:
    """Move raw bytes to/from one store of the registry, with storage-api's own access to it."""

    locator_model: Type[BaseModel]

    def __init__(self, config) -> None:
        self.config = config

    def fetch(self, locator) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        """Yield ``(relative_path, size, chunks)`` for the data at ``locator``.

        ``size`` is the exact byte length (mandatory — tar headers declare it
        before the body); ``chunks`` is a lazy iterator streamed straight from
        the store so peak memory is one chunk, not one whole object/series.
        A PACS series yields one entry per instance; an S3 object yields one.
        """
        raise NotImplementedError

    def list_files(self, locator) -> List[Tuple[str, Optional[int]]]:
        """``(relative_path, size)`` of each file at ``locator``, by the paths ``fetch`` yields, reading none of them.

        ``size`` is None where the store cannot tell it without reading the file.
        """
        raise NotImplementedError

    def open_file(self, locator, relpath: str) -> Tuple[int, Iterator[bytes]]:
        """``(size, chunks)`` of the file at ``relpath`` within ``locator``, as ``fetch`` gives them.

        ``relpath`` comes from the caller, who refuses unsafe paths first; the backend raises a 404 ``StorageError``
        for a path that is no file of ``locator``.
        """
        raise NotImplementedError

    def store(
        self,
        prefix: Optional[str],
        unit: str,
        immutable: bool,
        files: Iterable[Tuple[str, BinaryIO]],
    ) -> BaseModel:
        """Write ``(filename, reader)`` files and return the ``locator_model`` of what was written.

        ``prefix`` is the entity's path from the store's layout, None for a store without one. ``files`` is lazy
        and ``reader`` delivers the bytes while the request is still arriving, size unknown: read each file to its
        end before asking for the next. A reader raises ``UploadAborted`` if the request stops early; let it
        propagate so a half-written object is not completed.
        """
        raise NotImplementedError


class FileChanged(StorageError):
    """A file was removed or replaced after it was found: a ``RangedFile`` reads only the version it was found as."""

    def __init__(self, name: str) -> None:
        super().__init__(409, f"File {name} changed while it was read")


class RangedFile(Protocol):
    """One file of a folder: its ``name`` in the folder, its ``size``, and ``length`` bytes at ``offset`` of the
    version it was found as, ``FileChanged`` once that version is gone."""

    name: str
    size: int

    def read(self, offset: int, length: int) -> bytes: ...


class RangedFiles:
    """A store whose folder locations offer their files for reads of byte ranges; a reader of the files needs
    nothing else of the store. ``parallel_reads`` is how many reads one request may make at once."""

    parallel_reads: int

    def folder_files(self, locator) -> Optional[Iterator[RangedFile]]:
        """The files directly in the folder ``locator`` in the store's order, each listed as it is reached; None for
        a location that is no folder."""
        raise NotImplementedError

    def folder_file(self, locator, name: str) -> Optional[RangedFile]:
        """The file ``name`` directly in the folder ``locator``; None if it has none or the location is no folder."""
        raise NotImplementedError


def dicom_json(dataset: dict) -> bytes:
    """``dataset`` encoded as a JSON answer encodes it, so that an answer of many need not hold them all as dicts."""
    return json.dumps(dataset, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")).encode()


class DicomReader:
    """Read below the series level of a location that holds one DICOM series, as DICOMweb (PS3.18) answers.

    ``series`` and ``instance`` find what a location holds, each with one store call as a rule; the reads take what
    they return. Callers check ``sop_uid``, ``frames`` and ``path`` against the patterns in ``app.models`` first.
    A JSON read gives one DICOM JSON dataset per instance, each encoded by ``dicom_json``. Each URL in them
    (BulkDataURI, RetrieveURL) is relative to the entity's DICOM root ``/v1/entities/{id}/dicom/``, trailing slash
    included, not to the request URL: ``instances/<sop_uid>``, optionally followed by ``/metadata``,
    ``/frames/<frames>`` or ``/bulkdata/<path>``, and put after the read's ``prefix``, as it encodes the dataset.
    A retrieve of bytes gives ``(content_type, chunks)``: the media type, multipart boundary included, and the body
    read lazily; closing ``chunks`` releases the store connection. ``accept`` is the caller's Accept header, None if
    it sent none.
    """

    def series(self, locator) -> Optional[object]:
        """The series ``locator`` holds, for the series reads; None if it holds none."""
        raise NotImplementedError

    def instance(self, locator, sop_uid: str) -> Optional[object]:
        """The instance ``sop_uid`` of ``locator``, for the instance reads; None if ``locator`` holds no series, and
        a 404 ``StorageError`` if it holds one without that instance."""
        raise NotImplementedError

    def search_instances(self, series, prefix: str = "") -> List[bytes]:
        """One DICOM JSON dataset per instance, with at least the attributes of a QIDO-RS instance search."""
        raise NotImplementedError

    def retrieve_metadata(self, series, prefix: str = "") -> List[bytes]:
        """The header of each instance as DICOM JSON (WADO-RS metadata), bulk data by BulkDataURI."""
        raise NotImplementedError

    def retrieve_instance_metadata(self, instance, prefix: str = "") -> List[bytes]:
        """As ``retrieve_metadata`` for the one instance."""
        raise NotImplementedError

    def retrieve_series(self, series, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_instance(self, instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_frames(self, instance, frames: List[int], accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_bulkdata(self, instance, path: str, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_rendered(self, instance, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        """The instance rendered as an image by the store's defaults; a 501 ``StorageError`` from a store that has
        no renderer."""
        raise NotImplementedError
