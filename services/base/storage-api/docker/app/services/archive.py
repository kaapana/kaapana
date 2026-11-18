from __future__ import annotations

import io
import tarfile
import zipfile
from typing import Iterable, Iterator, Tuple

# See ``StorageBackend.fetch`` for the (arcname, size, chunks) contract.
FileStream = Iterable[Tuple[str, int, Iterator[bytes]]]

_BLOCK = tarfile.BLOCKSIZE  # 512


def stream_tar(files: FileStream) -> Iterator[bytes]:
    """Stream a tar archive of ``(arcname, size, chunks)`` members.

    Frames the tar manually so the response is drained *within* a member (not
    just between members): peak memory is ~one chunk regardless of member size.
    ``tarfile.TarInfo.tobuf`` produces the (PAX) header — PAX is pinned so long
    ``<entity-id>/<nested/s3/key>`` arcnames encode and re-read cleanly without
    appearing as extra ``getnames()`` entries.
    """
    for arcname, size, chunks in files:
        info = tarfile.TarInfo(name=arcname)
        info.size = size
        yield info.tobuf(tarfile.PAX_FORMAT)
        written = 0
        try:
            for chunk in chunks:
                written += len(chunk)
                yield chunk
        finally:
            # An archive closed mid-member releases the member's store stream now, not at garbage collection.
            getattr(chunks, "close", lambda: None)()
        if written != size:
            # A wrong size silently misframes the next member — fail loudly.
            raise ValueError(f"{arcname}: declared size {size} but streamed {written} bytes")
        pad = (-size) % _BLOCK
        if pad:
            yield b"\x00" * pad
    # End-of-archive marker: two zero blocks, always emitted (a zero-member
    # request still produces a valid empty tar).
    yield b"\x00" * (_BLOCK * 2)


class _ZipSink(io.RawIOBase):
    """Write-only, unseekable target for ``zipfile``: collects what it writes until drained."""

    def __init__(self) -> None:
        self._parts: list = []

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def drain(self) -> bytes:
        data = b"".join(self._parts)
        self._parts.clear()
        return data


def stream_zip(files: FileStream) -> Iterator[bytes]:
    """Stream a zip archive of ``(arcname, size, chunks)`` members, stored uncompressed.

    ``zipfile`` writes to an unseekable sink with data descriptors after each member and keeps only the
    central directory in memory, so peak memory is ~one chunk plus about 1 KB per member. The declared
    ``size`` lets ``zipfile`` pick zip64 headers for members over 2 GiB up front.
    """
    sink = _ZipSink()
    with zipfile.ZipFile(sink, mode="w") as zf:
        for arcname, size, chunks in files:
            info = zipfile.ZipInfo(arcname)
            info.file_size = size
            written = 0
            with zf.open(info, mode="w") as member:
                try:
                    for chunk in chunks:
                        written += len(chunk)
                        member.write(chunk)
                        yield sink.drain()
                finally:
                    getattr(chunks, "close", lambda: None)()  # as in stream_tar
                if written != size:
                    raise ValueError(f"{arcname}: declared size {size} but streamed {written} bytes")
            yield sink.drain()
    yield sink.drain()
