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
