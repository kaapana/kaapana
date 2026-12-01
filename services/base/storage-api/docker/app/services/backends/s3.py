from __future__ import annotations

import hashlib
import logging
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import BinaryIO, Iterable, Iterator, List, Literal, Optional, Tuple
from urllib.parse import urlsplit

from app.config import get_settings
from app.models import S3Locator
from app.registry import S3Store

from .base import FileChanged, RangedFiles, StorageBackend, StorageError

logger = logging.getLogger(__name__)
# botocore logs each signed request at DEBUG on these loggers, and the store's answers, which can echo the
# signed request and the access key id (SignatureDoesNotMatch). A filter drops those records
# whatever level logging is configured to later; a level set here could be undone.
for _name in ("botocore.endpoint", "botocore.auth", "botocore.parsers"):
    logging.getLogger(_name).addFilter(lambda record: record.levelno > logging.DEBUG)

_CHUNK_SIZE = 1 << 20  # 1 MiB — bound the bytes resident while streaming a member
_MIN_PART_SIZE = 8 << 20
_PARALLEL_PARTS = 4  # memory per upload is about (_PARALLEL_PARTS + 1) parts
_IMMUTABLE = "kaapana-immutable"  # object metadata (x-amz-meta-*) marking an object that is never overwritten
# Ranged reads one request makes at a time. The client's pool of 10 connections serves every request of the process:
# more at once do not wait for it, but open connections it then drops.
_PARALLEL_READS = 8


@contextmanager
def _translate_s3_errors() -> Iterator[None]:
    """Map an S3 failure to a :class:`StorageError`: an answer with a 4xx (e.g.
    ``AccessDenied`` -> 403) keeps that status and a request botocore refuses to
    send (an invalid bucket name, an empty key) is a 400; anything else is the
    store's fault and becomes a 502. That includes a 5xx and the connection
    errors and timeouts botocore raises once its retries are spent.
    """
    from botocore.exceptions import BotoCoreError, ClientError, EndpointResolutionError, ParamValidationError

    try:
        yield
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        error = exc.response.get("Error", {})
        if isinstance(status, int) and 400 <= status < 500:
            raise StorageError(
                status, error.get("Message") or error.get("Code") or "Object store request rejected"
            ) from exc
        raise StorageError(502, "Object store request failed") from exc
    except ParamValidationError as exc:
        raise StorageError(400, exc.kwargs.get("report", str(exc))) from exc
    except EndpointResolutionError as exc:
        # botocore's endpoint rules cannot place the bucket name anywhere (a malformed Outposts alias).
        raise StorageError(400, f"invalid bucket name: {exc}") from exc
    except BotoCoreError as exc:
        raise StorageError(502, "Object store request failed") from exc


def _safe_relpath(filename: str) -> str:
    """Normalise an upload file path to a safe relative key segment.

    Preserves sub-directory structure (so an uploaded folder keeps its layout)
    but strips traversal: drops leading slashes and ``.``/``..`` segments, with
    backslashes read as slashes, so a crafted name can't escape the prefix.
    """
    normalised = filename.replace("\\", "/")
    parts = [p for p in normalised.split("/") if p not in ("", ".", "..")]
    return "/".join(parts) or "object"


def _s3_client(store: S3Store):
    """A client for the store's endpoint, signing with the store's credentials, with its timeouts and attempts.

    Built once per store; boto3 clients are thread-safe.
    """
    import boto3
    from botocore.config import Config

    config = Config(
        s3={"addressing_style": "path"},
        signature_version="s3v4",
        connect_timeout=store.connect_timeout,
        read_timeout=store.read_timeout,
        retries={"mode": "standard", "total_max_attempts": store.max_attempts},
        # Plain SigV4 requests: the SDK's default checksums add headers and, over HTTPS, aws-chunked
        # bodies that not every S3-compatible store accepts.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    endpoint = str(store.endpoint_url).rstrip("/")
    client = boto3.session.Session().client(
        "s3",
        endpoint_url=endpoint,
        region_name=store.region,
        aws_access_key_id=store.access_key.get_secret_value(),
        aws_secret_access_key=store.secret_key.get_secret_value(),
        config=config,
    )
    target = urlsplit(endpoint)

    def only_to_the_store(request, **kwargs) -> None:
        url = urlsplit(request.url)
        if (url.scheme, url.hostname, url.port) != (target.scheme, target.hostname, target.port):
            raise StorageError(400, f"invalid bucket name {request.context.get('s3_redirect', {}).get('bucket')}")

    # botocore's endpoint rules move the host for some bucket names (S3 Express, Outposts aliases, ARNs), and a
    # later release may add more. Last before signing, so no credential is used for another host.
    client.meta.events.register_last("before-sign.s3", only_to_the_store)
    return client


def _head(client, bucket: str, key: str) -> Optional[dict]:
    """The object's HEAD answer, or None if the store refuses it."""
    from botocore.exceptions import ClientError

    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError:
        return None


def _existing(client, bucket: str, key: str) -> Optional[dict]:
    """The object's HEAD answer, None if there is no object; only a 404 counts as none, other failures raise."""
    from botocore.exceptions import ClientError

    with _translate_s3_errors():
        try:
            return client.head_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return None
            raise


def _landed(exc, client, bucket: str, key: str, etag: str, metadata: dict) -> bool:
    """Whether a write the SDK repeated after a lost reply went through the first time.

    The repeat then finds the upload gone or its condition broken by that first write; the object shows whether
    it is that write: its ETag and user metadata.
    """
    if exc.response.get("Error", {}).get("Code") not in ("NoSuchUpload", "PreconditionFailed"):
        return False
    head = _head(client, bucket, key)
    return head is not None and head["ETag"] == etag and head.get("Metadata", {}) == metadata


def _md5_etag(data: bytes) -> str:
    """The ETag S3 gives ``data`` written in one PUT or uploaded as one part."""
    return f'"{hashlib.md5(data).hexdigest()}"'


def _multipart_etag(parts: List[dict]) -> str:
    """The ETag S3 gives the object a multipart upload of ``parts`` completes."""
    digests = b"".join(bytes.fromhex(part["ETag"].strip('"')) for part in parts)
    return f'"{hashlib.md5(digests).hexdigest()}-{len(parts)}"'


def _stream_etag(reader: BinaryIO, part_size: int) -> str:
    """The ETag of the object ``_put_stream`` would write from ``reader``, read to its end one part at a time."""
    data = reader.read(part_size)
    if len(data) < part_size:
        return _md5_etag(data)
    parts: List[dict] = []
    while data:
        parts.append({"ETag": _md5_etag(data)})
        data = reader.read(part_size)
    return _multipart_etag(parts)


def _put_stream(
    client, bucket: str, key: str, reader: BinaryIO, part_size: int, metadata: dict, condition: dict
) -> None:
    """Write ``reader`` to ``bucket/key`` with the user ``metadata`` if the object meets ``condition``: one PUT
    if it ends within the first part, else a multipart upload with up to ``_PARALLEL_PARTS`` parts in flight,
    aborted on any failure.

    The part loop is ours, not boto3's ``upload_fileobj``: after a failed part that still reads its source
    to the end, which here would be the rest of the client's upload.
    """
    from botocore.exceptions import ClientError

    data = reader.read(part_size)
    if len(data) < part_size:
        with _translate_s3_errors():
            try:
                client.put_object(Bucket=bucket, Key=key, Body=data, Metadata=metadata, **condition)
            except ClientError as exc:
                if not _landed(exc, client, bucket, key, _md5_etag(data), metadata):
                    raise
        return
    with _translate_s3_errors():
        upload_id = client.create_multipart_upload(Bucket=bucket, Key=key, Metadata=metadata)["UploadId"]

    def put_part(number: int, body: bytes) -> dict:
        response = client.upload_part(Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=body)
        return {"PartNumber": number, "ETag": response["ETag"]}

    pool = ThreadPoolExecutor(_PARALLEL_PARTS)
    try:
        with _translate_s3_errors():
            pending: set = set()
            parts: List[dict] = []
            number = 1
            while data:
                pending.add(pool.submit(put_part, number, data))
                del data  # the part's bytes now live only as long as its upload
                # Block only on a full window; a part that has already failed raises here.
                full = len(pending) >= _PARALLEL_PARTS
                done, pending = wait(pending, timeout=None if full else 0, return_when=FIRST_COMPLETED)
                parts += [future.result() for future in done]
                data = reader.read(part_size)
                number += 1
            parts += [future.result() for future in pending]
            parts.sort(key=lambda part: part["PartNumber"])
            try:
                client.complete_multipart_upload(
                    Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}, **condition
                )
            except ClientError as exc:
                if not _landed(exc, client, bucket, key, _multipart_etag(parts), metadata):
                    if exc.response.get("Error", {}).get("Code") == "NoSuchUpload":
                        raise StorageError(502, "Object store request failed") from exc
                    raise
    except BaseException:
        pool.shutdown()  # an abort sent before the parts in flight end could be overtaken by them
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except Exception:
            logger.warning("Could not abort the multipart upload of %s/%s", bucket, key)
        raise
    finally:
        pool.shutdown()


class _ObjectChunks:
    """The chunks of one GET; closing it releases the store connection, also before its first chunk is read."""

    def __init__(self, body) -> None:
        self._body = body
        self._chunks = body.iter_chunks(_CHUNK_SIZE)

    def __iter__(self) -> "_ObjectChunks":
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._chunks)
        except StopIteration:
            self._body.close()
            raise

    def close(self) -> None:
        self._body.close()


@contextmanager
def _pinned(name: str) -> Iterator[None]:
    """As ``_translate_s3_errors``, and ``FileChanged`` once the object is no longer the version first seen: no read
    goes past the size seen with it, so a 404, 412 or 416 means it was removed or replaced."""
    try:
        with _translate_s3_errors():
            yield
    except StorageError as exc:
        if exc.status_code in (404, 412, 416):
            raise FileChanged(name) from exc
        raise


class _ObjectSource:
    """An object of a folder read in ranges (``RangedFile``): ranged GETs, each on condition that the object is still
    the version listed or found first, so that no answer mixes bytes of two versions."""

    def __init__(self, client, bucket: str, key: str, size: int, etag: str, name: str) -> None:
        self._client, self._bucket, self._key, self._etag = client, bucket, key, etag
        self.size, self.name = size, name

    def read(self, offset: int, length: int) -> bytes:
        if not length:  # no Range names zero bytes
            return b""
        with _pinned(self.name):
            body = self._client.get_object(
                Bucket=self._bucket, Key=self._key, Range=f"bytes={offset}-{offset + length - 1}", IfMatch=self._etag
            )["Body"]
            try:
                return body.read()
            finally:
                body.close()


class S3Backend(StorageBackend, RangedFiles):
    """An S3 store's objects; those directly in a folder are offered for ranged reads, each pinned to its ETag."""

    locator_model = S3Locator
    parallel_reads = _PARALLEL_READS

    def __init__(self, config: S3Store) -> None:
        super().__init__(config)
        self._client = _s3_client(config)

    def create_bucket(self) -> None:
        """Create the store's bucket unless it exists; each worker process calls it at startup."""
        from botocore.exceptions import ClientError

        params: dict = {"Bucket": self.config.bucket}
        if self.config.region != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": self.config.region}
        with _translate_s3_errors():
            try:
                self._client.create_bucket(**params)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                    raise

    def _open_object(self, key: str) -> Tuple[int, Iterator[bytes]]:
        """GET an object; return its exact length and a lazy chunk iterator.

        The length comes from the GET itself so it always matches the bytes that
        follow, and botocore leaves content-encoded objects raw for the same
        reason. The response is closed when the iterator is exhausted or closed,
        so it lives exactly as long as its chunks are pulled and only one object
        is open at a time.
        """
        with _translate_s3_errors():
            response = self._client.get_object(Bucket=self.config.bucket, Key=key)
        return response["ContentLength"], _ObjectChunks(response["Body"])

    def _member_name(self, key: str) -> str:
        """An object's name in an archive: its key without the layout's leading folders, which are the same
        for all files of an upload; the whole key in a store without a layout or for a key of another shape.
        """
        folders = self.config.layout.count("/") if self.config.layout else 0
        parts = key.split("/")
        return "/".join(parts[folders:]) if folders and len(parts) > folders else key

    def _objects(self, prefix: str) -> Iterator[Tuple[str, str, int]]:
        """``(relative_path, key, size)`` of each object under the folder ``prefix``, as the listing gives them."""
        with _translate_s3_errors():
            pages = self._client.get_paginator("list_objects_v2").paginate(Bucket=self.config.bucket, Prefix=prefix)
            for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if key.endswith("/"):  # skip explicit directory markers
                        continue
                    yield key[len(prefix) :] or key.rsplit("/", 1)[-1], key, obj["Size"]

    def fetch(self, locator: S3Locator) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        if not locator.is_prefix:
            size, chunks = self._open_object(locator.key)
            yield self._member_name(locator.key), size, chunks
            return

        for relpath, key, _size in self._objects(locator.key):
            size, chunks = self._open_object(key)
            yield relpath, size, chunks

    def list_files(self, locator: S3Locator) -> List[Tuple[str, Optional[int]]]:
        if not locator.is_prefix:
            with _translate_s3_errors():
                head = self._client.head_object(Bucket=self.config.bucket, Key=locator.key)
            return [(self._member_name(locator.key), head["ContentLength"])]
        return [(relpath, size) for relpath, _key, size in self._objects(locator.key)]

    def open_file(self, locator: S3Locator, relpath: str) -> Tuple[int, Iterator[bytes]]:
        if locator.is_prefix:
            return self._open_object(locator.key + relpath)
        if relpath != self._member_name(locator.key):
            raise StorageError(404, f"No file {relpath!r} in this location")
        return self._open_object(locator.key)

    def folder_files(self, locator: S3Locator) -> Optional[Iterator[_ObjectSource]]:
        """The objects directly in the folder ``locator`` in listing order, each pinned to the version listed; each
        page of the listing is fetched as it is reached. None for a location of one object."""
        return self._folder_files(locator) if locator.is_prefix else None

    def _folder_files(self, locator: S3Locator) -> Iterator[_ObjectSource]:
        with _translate_s3_errors():
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.config.bucket, Prefix=locator.key, Delimiter="/"
            )
            for page in pages:
                for listed in page.get("Contents", []):
                    yield _ObjectSource(
                        self._client,
                        self.config.bucket,
                        listed["Key"],
                        listed["Size"],
                        listed["ETag"],
                        listed["Key"][len(locator.key) :],
                    )

    def folder_file(self, locator: S3Locator, name: str) -> Optional[_ObjectSource]:
        """The object ``name`` of the folder, pinned to the version HEAD finds."""
        if not locator.is_prefix:
            return None
        key = f"{locator.key}{name}"
        head = _existing(self._client, self.config.bucket, key)
        if head is None:
            return None
        return _ObjectSource(self._client, self.config.bucket, key, head["ContentLength"], head["ETag"], name)

    def store(
        self,
        prefix: str,
        unit: Literal["file", "folder"],
        immutable: bool,
        files: Iterable[Tuple[str, BinaryIO]],
    ) -> S3Locator:
        """Write ``(filename, reader)`` files under ``prefix``; return the location of what was written."""
        bucket = self.config.bucket
        # The size is unknown while the body streams in; S3 allows 10000 parts, so the cap sets the part size.
        part_size = max(_MIN_PART_SIZE, -(-get_settings().max_upload_bytes // 10_000))
        metadata = {_IMMUTABLE: "true"} if immutable else {}
        # A failure keeps the files already stored: deleting any could remove one another request has
        # written since. A repeated upload to the same prefix overwrites the mutable ones.
        keys: List[str] = []
        for filename, reader in files:
            if unit == "file" and keys:
                raise ValueError("Upload unit 'file' expects exactly one file, got more")
            # Preserve the relative path under the prefix (so an uploaded folder keeps
            # its structure), but defend the object namespace against traversal.
            key = f"{prefix}{_safe_relpath(filename)}"
            head = _existing(self._client, bucket, key)
            if head is not None and head.get("Metadata", {}).get(_IMMUTABLE) == "true":
                # A repeat of an upload that failed after writing this file sends the same bytes; they count as
                # written, so that the repeat can complete the upload and record its location.
                if head.get("Metadata", {}) != metadata or _stream_etag(reader, part_size) != head["ETag"]:
                    raise StorageError(409, f"Object {key} is immutable")
            else:
                # Replace exactly what HEAD saw, never what another upload wrote since.
                condition = {"IfNoneMatch": "*"} if head is None else {"IfMatch": head["ETag"]}
                try:
                    _put_stream(self._client, bucket, key, reader, part_size, metadata, condition)
                except StorageError as exc:
                    if exc.status_code == 412:
                        raise StorageError(409, f"Object {key} was changed by another upload meanwhile") from exc
                    raise
            keys.append(key)

        if unit == "file":
            # The endpoint refuses a body without files, so there is one key.
            return S3Locator(key=keys[0])
        return S3Locator(key=prefix, is_prefix=True)
