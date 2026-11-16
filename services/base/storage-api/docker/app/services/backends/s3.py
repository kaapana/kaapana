from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from io import BytesIO
from typing import Iterable, Iterator, List, Optional, Tuple

from app.config import get_settings
from app.models import S3Coordinate

from .base import StorageBackend, StorageError

logger = logging.getLogger(__name__)

_STS_NS = {"ns": "https://sts.amazonaws.com/doc/2011-06-15/"}
_TIMEOUT = 30
_CHUNK_SIZE = 1 << 20  # 1 MiB — bound the bytes resident while streaming a member


@contextmanager
def _translate_s3_errors() -> Iterator[None]:
    """Map a MinIO failure to a :class:`StorageError`: an ``S3Error`` that carries
    a 4xx (e.g. ``AccessDenied`` -> 403) keeps that status; anything else is the
    store's fault and becomes a 502. That includes urllib3's ``MaxRetryError``,
    which minio raises once its pool has retried a 5xx or a dropped connection.
    """
    from minio.error import MinioException, S3Error
    from urllib3.exceptions import HTTPError

    try:
        yield
    except (MinioException, HTTPError) as exc:
        status = getattr(exc.response, "status", None) if isinstance(exc, S3Error) else None
        if isinstance(status, int) and 400 <= status < 500:
            raise StorageError(status, exc.message or exc.code or "Object store request rejected") from exc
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


def _minio_client(access_token: str, endpoint: str):
    """Exchange the caller's access token for temporary MinIO credentials.

    Uses AssumeRoleWithWebIdentity so storage-api needs no static MinIO secret
    and inherits the caller's project scope.
    """
    import requests
    from minio import Minio

    try:
        # Token in the form body, never the URL: request errors quote the URL, so it would reach the log.
        response = requests.post(
            f"http://{endpoint}",
            data={"Action": "AssumeRoleWithWebIdentity", "WebIdentityToken": access_token, "Version": "2011-06-15"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise StorageError(502, "Object store STS unreachable") from exc
    if not response.ok:
        if response.status_code < 500:
            raise StorageError(401, f"Object store rejected the access token (STS HTTP {response.status_code})")
        raise StorageError(502, f"Object store STS failed (HTTP {response.status_code})")
    try:
        creds = ET.fromstring(response.text).find(".//ns:Credentials", _STS_NS)
    except ET.ParseError as exc:
        raise StorageError(502, "MinIO STS response did not contain credentials") from exc
    if creds is None:
        raise StorageError(502, "MinIO STS response did not contain credentials")

    def _field(tag: str) -> str:
        element = creds.find(f"ns:{tag}", _STS_NS)
        if element is None or element.text is None:
            raise StorageError(502, f"MinIO STS response missing credential field '{tag}'")
        return element.text

    return Minio(
        endpoint,
        access_key=_field("AccessKeyId"),
        secret_key=_field("SecretAccessKey"),
        session_token=_field("SessionToken"),
        secure=False,
    )


class S3Backend(StorageBackend):
    store_type = "s3"

    def _open_object(self, client, bucket: str, key: str) -> Tuple[int, Iterator[bytes]]:
        """GET an object; return its exact length and a lazy chunk iterator.

        The length comes from the GET itself so it always matches the bytes that
        follow, and ``decode_content=False`` keeps content-encoded objects raw for
        the same reason. The response is closed and released when the iterator
        finishes or is dropped, so it lives exactly as long as its chunks are
        pulled and only one object is open at a time.
        """
        with _translate_s3_errors():
            response = client.get_object(bucket, key)
        size = int(response.headers["Content-Length"])

        def _chunks() -> Iterator[bytes]:
            try:
                yield from response.stream(_CHUNK_SIZE, decode_content=False)
            finally:
                response.close()
                response.release_conn()

        return size, _chunks()

    def fetch(
        self, coordinate: S3Coordinate, access_token: Optional[str]
    ) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        if not access_token:
            raise StorageError(401, "Missing access token")

        endpoint = get_settings().minio_url
        client = _minio_client(access_token, endpoint)

        if not coordinate.is_prefix:
            # Single object → one file at the entity-folder root.
            name = coordinate.key.rstrip("/").split("/")[-1] or "object"
            size, chunks = self._open_object(client, coordinate.bucket, coordinate.key)
            yield name, size, chunks
            return

        # Folder coordinate → every object under the prefix, internal structure
        # preserved (relpath is the object key minus the prefix).
        prefix = coordinate.key
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        with _translate_s3_errors():
            for obj in client.list_objects(coordinate.bucket, prefix=prefix, recursive=True):
                key = obj.object_name
                if key.endswith("/"):  # skip explicit directory markers
                    continue
                relpath = key[len(prefix) :] or key.rsplit("/", 1)[-1]
                size, chunks = self._open_object(client, coordinate.bucket, key)
                yield relpath, size, chunks

    def store(
        self,
        target,
        files: Iterable[Tuple[str, bytes]],
        access_token: Optional[str],
    ) -> List[S3Coordinate]:
        if not access_token:
            raise StorageError(401, "Missing access token")

        endpoint = get_settings().minio_url
        client = _minio_client(access_token, endpoint)

        prefix = target.key_prefix or ""
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        unit = getattr(target, "unit", "folder")
        files = list(files)
        if unit == "file":
            if len(files) != 1:
                raise ValueError(f"Upload unit 'file' expects exactly one file, got {len(files)}")
        elif not prefix:
            # A folder coordinate with an empty prefix would later list the whole
            # bucket on fetch — refuse it rather than mint that footgun.
            raise ValueError("Upload unit 'folder' requires a non-empty key_prefix")

        coordinates: List[S3Coordinate] = []
        for filename, content in files:
            # Preserve the relative path under the prefix (so an uploaded folder keeps
            # its structure), but defend the object namespace against traversal.
            relpath = _safe_relpath(filename)
            key = f"{prefix}{relpath}"
            with _translate_s3_errors():
                client.put_object(
                    target.bucket,
                    key,
                    BytesIO(content),
                    length=len(content),
                )
            if unit == "file":
                # Single object coordinate addressing exactly this key.
                coordinates.append(S3Coordinate(bucket=target.bucket, key=key))

        if unit == "folder":
            # One coordinate for the whole folder; fetch lists everything under it.
            coordinates.append(S3Coordinate(bucket=target.bucket, key=prefix, is_prefix=True))
        return coordinates
