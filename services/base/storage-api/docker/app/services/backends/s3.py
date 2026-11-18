from __future__ import annotations

import logging
import re
import threading
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from typing import Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from app.config import get_settings
from app.models import S3Coordinate

from .base import StorageBackend, StorageError

logger = logging.getLogger(__name__)
# botocore logs each signed request, temporary session token included, at DEBUG on these loggers, and the
# store's answers, which can echo the signed request (SignatureDoesNotMatch). A filter drops those records
# whatever level logging is configured to later; a level set here could be undone.
for _name in ("botocore.endpoint", "botocore.auth", "botocore.parsers"):
    logging.getLogger(_name).addFilter(lambda record: record.levelno > logging.DEBUG)

_STS_NS = {"ns": "https://sts.amazonaws.com/doc/2011-06-15/"}
_CHUNK_SIZE = 1 << 20  # 1 MiB — bound the bytes resident while streaming a member
_session = None
_session_lock = threading.Lock()
_PLAIN_BUCKET = re.compile(r"[a-zA-Z0-9.\-_]{1,255}")  # botocore's plain bucket name; an ARN is refused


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


def _check_bucket(bucket: str) -> None:
    if not _PLAIN_BUCKET.fullmatch(bucket):
        raise StorageError(400, f"invalid bucket name {bucket}")


def _s3_client(access_token: str, endpoint: str):
    """Exchange the caller's access token for temporary S3 credentials and return a client using them.

    Uses AssumeRoleWithWebIdentity so storage-api needs no static store secret
    and inherits the caller's project scope. STS is called by hand: boto3's STS
    client demands a role ARN and logs the token at DEBUG.
    """
    import boto3
    import requests
    from botocore.config import Config

    settings = get_settings()
    try:
        # Token in the form body, never the URL: request errors quote the URL, so it would reach the log.
        response = requests.post(
            endpoint,
            data={"Action": "AssumeRoleWithWebIdentity", "WebIdentityToken": access_token, "Version": "2011-06-15"},
            timeout=(settings.s3_connect_timeout, settings.s3_read_timeout),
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
        raise StorageError(502, "Object store STS response did not contain credentials") from exc
    if creds is None:
        raise StorageError(502, "Object store STS response did not contain credentials")

    def _field(tag: str) -> str:
        element = creds.find(f"ns:{tag}", _STS_NS)
        if element is None or element.text is None:
            raise StorageError(502, f"Object store STS response missing credential field '{tag}'")
        return element.text

    config = Config(
        s3={"addressing_style": "path"},
        signature_version="s3v4",
        connect_timeout=settings.s3_connect_timeout,
        read_timeout=settings.s3_read_timeout,
        retries={"mode": "standard", "total_max_attempts": settings.s3_max_attempts},
        # Plain SigV4 requests: the SDK's default checksums add headers and, over HTTPS, aws-chunked
        # bodies that not every S3-compatible store accepts.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    global _session
    with _session_lock:  # a boto3 session is not thread-safe; the clients it creates are
        if _session is None:
            _session = boto3.session.Session()
        client = _session.client(
            "s3",
            endpoint_url=endpoint,
            region_name=settings.s3_region,
            aws_access_key_id=_field("AccessKeyId"),
            aws_secret_access_key=_field("SecretAccessKey"),
            aws_session_token=_field("SessionToken"),
            config=config,
        )
    store = urlsplit(endpoint)

    def only_to_the_store(request, **kwargs) -> None:
        url = urlsplit(request.url)
        if (url.scheme, url.hostname, url.port) != (store.scheme, store.hostname, store.port):
            raise StorageError(400, f"invalid bucket name {request.context.get('s3_redirect', {}).get('bucket')}")

    # botocore's endpoint rules move the host for some bucket names (S3 Express, Outposts aliases, ARNs), and a
    # later release may add more. Last before signing, so no credential is used for another host.
    client.meta.events.register_last("before-sign.s3", only_to_the_store)
    return client


class S3Backend(StorageBackend):
    store_type = "s3"

    def _open_object(self, client, bucket: str, key: str) -> Tuple[int, Iterator[bytes]]:
        """GET an object; return its exact length and a lazy chunk iterator.

        The length comes from the GET itself so it always matches the bytes that
        follow, and botocore leaves content-encoded objects raw for the same
        reason. The response is closed when the iterator finishes or is dropped,
        so it lives exactly as long as its chunks are pulled and only one object
        is open at a time.
        """
        with _translate_s3_errors():
            response = client.get_object(Bucket=bucket, Key=key)
        size = response["ContentLength"]
        body = response["Body"]

        def _chunks() -> Iterator[bytes]:
            try:
                yield from body.iter_chunks(_CHUNK_SIZE)
            finally:
                body.close()

        return size, _chunks()

    def fetch(
        self, coordinate: S3Coordinate, access_token: Optional[str]
    ) -> Iterator[Tuple[str, int, Iterator[bytes]]]:
        if not access_token:
            raise StorageError(401, "Missing access token")
        _check_bucket(coordinate.bucket)

        endpoint = get_settings().s3_endpoint_url
        client = _s3_client(access_token, endpoint)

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
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=coordinate.bucket, Prefix=prefix):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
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
        _check_bucket(target.bucket)

        endpoint = get_settings().s3_endpoint_url
        client = _s3_client(access_token, endpoint)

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
                client.put_object(Bucket=target.bucket, Key=key, Body=content)
            if unit == "file":
                # Single object coordinate addressing exactly this key.
                coordinates.append(S3Coordinate(bucket=target.bucket, key=key))

        if unit == "folder":
            # One coordinate for the whole folder; fetch lists everything under it.
            coordinates.append(S3Coordinate(bucket=target.bucket, key=prefix, is_prefix=True))
        return coordinates
