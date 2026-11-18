"""Pass-through multipart upload: file parts reach the store while the request body is still arriving.

The body is parsed incrementally with python-multipart (Starlette's ``request.form()`` would spool every
file to /tmp first). The ``descriptor`` field before the first file is kept, other fields are skipped unread;
each ``files`` part is then handed to a sync consumer running in a worker thread as a blocking file-like
reader, fed through a bounded queue, so memory per upload is the queue plus what the store client buffers.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import BinaryIO, Callable, Deque, Iterator, Optional, Tuple, TypeVar, Union

import anyio
import anyio.from_thread
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header
from starlette.requests import Request

from app.services.backends.base import StorageError

T = TypeVar("T")

_QUEUE_ITEMS = 16  # request chunks queued for the store thread; uvicorn passes on up to ~256 KB each
_MAX_FIELD_BYTES = 1 << 20
_IDLE_SECONDS = 120  # a stalled client must not hold a worker thread and an open store write
# Uploads writing to a store at once in this worker process. Each holds a thread and tens of MiB; the limit keeps
# them off the threads downloads and health checks need. A further upload waits and reads none of its files.
_UPLOADS = anyio.CapacityLimiter(4)
SLOT_WAIT_SECONDS = 60  # then a waiting upload is answered instead of holding its connection without end
_END = object()
_SKIP = object()

# Queue events: a file name opens a file part, bytes are its data, None ends it, _END ends the body.
_Event = Union[str, bytes, None, object]


class UploadAborted(Exception):
    """The request stopped before its last file part was complete; the store must not keep the object."""


class UploadsBusy(Exception):
    """No upload slot came free within ``SLOT_WAIT_SECONDS``; none of the files was read."""


class _PartReader:
    """Blocking reader over one file part; ``read(n)`` returns n bytes unless the part ends first."""

    def __init__(self, receive: Callable[[], _Event]) -> None:
        self._receive = receive
        self._pending = b""
        self._eof = False

    def read(self, size: int = -1) -> bytes:
        # One join per read: the store asks for whole parts, the request arrives in much smaller chunks.
        chunks, have = [self._pending], len(self._pending)
        while (size < 0 or have < size) and not self._eof:
            chunk = self._receive()
            if chunk is None:
                self._eof = True
            else:
                chunks.append(chunk)
                have += len(chunk)
        data = b"".join(chunks)
        if size < 0:
            self._pending = b""
            return data
        self._pending = data[size:]
        return data[:size]


class MultipartUpload:
    """One multipart request body, parsed as it arrives and capped at ``max_bytes``."""

    def __init__(self, request: Request, max_bytes: int) -> None:
        if int(request.headers.get("content-length", 0)) > max_bytes:
            raise StorageError(413, f"Request body exceeds {max_bytes} bytes")
        content_type, params = parse_options_header(request.headers.get("content-type"))
        if content_type != b"multipart/form-data" or b"boundary" not in params:
            raise ValueError("Expected a multipart/form-data body")
        self._chunks = request.stream()
        self._max_bytes = max_bytes
        self._received = 0
        self._events: Deque[_Event] = deque()
        self.descriptor: Optional[bytes] = None
        self._file_seen = False
        self._header_field = b""
        self._header_value = b""
        self._disposition = b""
        self._field: Union[None, bytearray, object] = None  # None: a file part; _SKIP: a field not kept
        self._parser = MultipartParser(
            params[b"boundary"],
            {
                "on_part_begin": self._on_part_begin,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._on_header_end,
                "on_headers_finished": self._on_headers_finished,
                "on_part_data": self._on_part_data,
                "on_part_end": self._on_part_end,
                "on_end": lambda: self._events.append(_END),
            },
        )

    # python-multipart callbacks (sync, called from parser.write)
    def _on_part_begin(self) -> None:
        self._disposition = b""

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_field += data[start:end]

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def _on_header_end(self) -> None:
        if self._header_field.lower() == b"content-disposition":
            self._disposition = self._header_value
        self._header_field = self._header_value = b""

    def _on_headers_finished(self) -> None:
        _, options = parse_options_header(self._disposition)
        name = options.get(b"name", b"").decode()
        if b"filename" in options and name == "files":
            self._field = None
            self._file_seen = True
            self._events.append(options[b"filename"].decode() or "object")
        elif name == "descriptor" and not self._file_seen:  # after the first file it comes too late to steer
            self._field = bytearray()
        else:
            self._field = _SKIP

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._field is None:
            self._events.append(data[start:end])
        elif self._field is not _SKIP:
            self._field.extend(data[start:end])
            if len(self._field) > _MAX_FIELD_BYTES:
                raise ValueError(f"Form field 'descriptor' exceeds {_MAX_FIELD_BYTES} bytes")

    def _on_part_end(self) -> None:
        if self._field is None:
            self._events.append(None)
        elif self._field is not _SKIP:
            self.descriptor = bytes(self._field)

    async def _feed(self) -> None:
        try:
            with anyio.fail_after(_IDLE_SECONDS):
                chunk = await anext(self._chunks, None)
        except TimeoutError:
            raise StorageError(408, f"No upload data for {_IDLE_SECONDS} s") from None
        if chunk is None:
            raise ValueError("Multipart body ended before its closing boundary")
        self._received += len(chunk)
        # Content-Length can be absent (chunked); the running count is what holds the cap.
        if self._received > self._max_bytes:
            raise StorageError(413, f"Request body exceeds {self._max_bytes} bytes")
        self._parser.write(chunk)

    async def read_fields(self) -> bool:
        """Read up to the first file part and the ``descriptor`` before it. False if there is no file part."""
        while not self._events:
            await self._feed()
        return self._events[0] is not _END

    async def stream_files(self, consume: Callable[[Iterator[Tuple[str, BinaryIO]]], T]) -> T:
        """Run ``consume(files)`` in a worker thread while the rest of the body is fed to it."""
        send, receive = anyio.create_memory_object_stream(_QUEUE_ITEMS)

        def _receive() -> _Event:
            try:
                return anyio.from_thread.run(receive.receive)
            except anyio.EndOfStream:
                raise UploadAborted("The upload ended before its last file was complete") from None

        def _files() -> Iterator[Tuple[str, BinaryIO]]:
            while (name := _receive()) is not _END:
                yield name, _PartReader(_receive)

        started = anyio.Event()

        def _consume() -> T:
            anyio.from_thread.run_sync(started.set)
            try:
                return consume(_files())
            finally:
                anyio.from_thread.run_sync(receive.close)

        consumer = asyncio.ensure_future(anyio.to_thread.run_sync(_consume, limiter=_UPLOADS))
        try:
            with send:
                try:
                    with anyio.fail_after(SLOT_WAIT_SECONDS):
                        await started.wait()
                except TimeoutError:
                    consumer.cancel()  # still queued for a slot, so there is no store write to wait for
                    raise UploadsBusy from None
                while True:
                    while self._events:
                        event = self._events.popleft()
                        await send.send(event)
                        if event is _END:
                            return await consumer
                    await self._feed()
        except anyio.BrokenResourceError:
            return await consumer  # the consumer stopped early; its result or error is the answer
        except BaseException:
            # send is closed, so the consumer's next read raises UploadAborted; let it abort its write first.
            await asyncio.gather(consumer, return_exceptions=True)
            raise
