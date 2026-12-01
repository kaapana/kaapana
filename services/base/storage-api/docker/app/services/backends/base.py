from __future__ import annotations

from typing import BinaryIO, Iterable, Iterator, List, Optional, Tuple, Type

from pydantic import BaseModel


class StorageError(Exception):
    """A backend operation failed with a status the API can map directly.

    Backends raise this for every expected store failure: a 4xx the caller can
    act on, or 502 when the store itself failed. ``status_code`` is the HTTP
    status to surface; ``detail`` is the client-facing message.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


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


class DicomReader:
    """Read below the series level of a location that holds one DICOM series, as DICOMweb (PS3.18) answers.

    Callers check ``sop_uid``, ``frames`` and ``path`` against the patterns in ``app.models`` first. Each URL in the
    DICOM JSON (BulkDataURI, RetrieveURL) is relative to the entity's DICOM root ``/v1/entities/{id}/dicom/``, trailing
    slash included, not to the request URL: ``instances/<sop_uid>``, optionally followed by ``/metadata``,
    ``/frames/<frames>`` or ``/bulkdata/<path>``. A retrieve of bytes gives ``(content_type, chunks)``:
    the media type, multipart boundary included, and the body read lazily; closing ``chunks`` releases the store
    connection. ``accept`` is the caller's Accept header, None if it sent none.
    """

    def search_instances(self, locator) -> List[dict]:
        """One DICOM JSON object per instance, with at least the attributes of a QIDO-RS instance search."""
        raise NotImplementedError

    def retrieve_metadata(self, locator) -> List[dict]:
        """The header of each instance as DICOM JSON (WADO-RS metadata), bulk data by BulkDataURI."""
        raise NotImplementedError

    def retrieve_instance_metadata(self, locator, sop_uid: str) -> List[dict]:
        """As ``retrieve_metadata`` for the one instance ``sop_uid``."""
        raise NotImplementedError

    def retrieve_series(self, locator, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_instance(self, locator, sop_uid: str, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_frames(
        self, locator, sop_uid: str, frames: List[int], accept: Optional[str]
    ) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError

    def retrieve_bulkdata(self, locator, sop_uid: str, path: str, accept: Optional[str]) -> Tuple[str, Iterator[bytes]]:
        raise NotImplementedError
