from __future__ import annotations

from typing import BinaryIO, Iterable, Iterator, List, Optional, Tuple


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
    """Move raw bytes to/from a single store, store-agnostically.

    Implementations are stateless singletons; the per-request access token is
    passed into :meth:`fetch`/:meth:`store` so the service holds no credentials
    of its own.
    """

    store_type: str = ""

    def fetch(self, coordinate, access_token: Optional[str]) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        """Yield ``(relative_path, size, chunks)`` for the data at ``coordinate``.

        ``size`` is the exact byte length (mandatory — tar headers declare it
        before the body); ``chunks`` is a lazy iterator streamed straight from
        the store so peak memory is one chunk, not one whole object/series.
        A PACS series yields one entry per instance; an S3 object yields one.
        """
        raise NotImplementedError

    def store(
        self,
        target,
        files: Iterable[Tuple[str, BinaryIO]],
        access_token: Optional[str],
    ) -> List:
        """Write ``(filename, reader)`` files to ``target`` and return the
        concrete storage coordinates the bytes are now addressable by.

        ``files`` is lazy and ``reader`` delivers the bytes while the request is
        still arriving, size unknown: read each file to its end before asking for
        the next. A reader raises ``UploadAborted`` if the request stops early;
        let it propagate so a half-written object is not completed.
        """
        raise NotImplementedError
