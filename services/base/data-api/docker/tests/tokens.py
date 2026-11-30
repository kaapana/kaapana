"""Access tokens for the tests, and the OpenID provider a data-api verifies them against.

In-process suites sign with a key made here; conftest serves its discovery document and JWKS and points the
app at them. A server for the live suite trusts a provider started as a script, which writes its key::

    python tests/tokens.py 8094 /tmp/live-key.pem &
    OPENID_CONFIG_URL=http://127.0.0.1:8094/.well-known/openid-configuration uvicorn app.main:app --port 8093 &
    DATA_API_LIVE_URL=http://127.0.0.1:8093/v1 DATA_API_LIVE_SIGNING_KEY=/tmp/live-key.pem pytest tests -o python_files='*_live.py'
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "http://data-api-tests"
AUDIENCE = "kaapana"
# A project for tests that need just one: sent as the Project header, it gives creates without permissions one.
TEST_PROJECT = "00000000-0000-4000-8000-00000000a11e"


@functools.cache
def _signing_key() -> rsa.RSAPrivateKey:
    path = os.environ.get("DATA_API_LIVE_SIGNING_KEY")
    if path:
        return serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _kid(key: rsa.RSAPrivateKey) -> str:
    # Per key, so a server that cached another run's JWKS fetches it again.
    der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


def token(
    sub: str = "test-admin",
    *,
    admin: bool = False,
    read: Iterable[UUID | str] = (),
    write: Iterable[UUID | str] = (),
    signed_by: rsa.RSAPrivateKey | None = None,
    **claims,
) -> str:
    """A token with metadata ``read``/``write`` rights in those projects; ``signed_by`` forges its signature."""
    key = _signing_key()
    payload = {
        "sub": sub,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "exp": int(time.time()) + 3600,
        "realm_access": {"roles": ["user", "admin"] if admin else ["user"]},
        "kaapana.ai/metadata": [f"read_{p}" for p in read] + [f"write_{p}" for p in write],
        **claims,
    }
    return jwt.encode(payload, signed_by or key, algorithm="RS256", headers={"kid": _kid(key)})


def unsigned(alg: str) -> str:
    """An admin token naming this key that RS256 never signed: ``none``, or ``HS256`` keyed with the public key."""
    key = _signing_key()
    header = {"alg": alg, "typ": "JWT", "kid": _kid(key)}
    claims = {"sub": "forger", "iss": ISSUER, "aud": AUDIENCE, "exp": int(time.time()) + 3600}
    claims["realm_access"] = {"roles": ["admin"]}
    signing_input = b".".join(_b64(json.dumps(part).encode()) for part in (header, claims))
    if alg == "none":
        return (signing_input + b".").decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return (signing_input + b"." + _b64(hmac.new(public, signing_input, hashlib.sha256).digest())).decode()


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def headers(token: str, project: UUID | str | None = None) -> dict[str, str]:
    sent = {"Authorization": f"Bearer {token}"}
    if project is not None:
        sent["Project"] = json.dumps({"id": str(project)})
    return sent


def admin_headers(project: UUID | str | None = None) -> dict[str, str]:
    return headers(token(admin=True), project)


def admin_access(project: UUID | None = None):
    """What an admin's request carries, for tests that call endpoint functions directly."""
    from app.auth import Access
    from data_api_auth import Caller

    return Access(Caller(sub="test-admin", is_admin=True, projects={}), project)


class _Provider(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        key = self.server.signing_key
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        documents = {
            "/.well-known/openid-configuration": {
                "issuer": ISSUER,
                "jwks_uri": f"http://127.0.0.1:{self.server.server_port}/certs",
            },
            "/certs": {"keys": [{**jwk, "kid": _kid(key), "use": "sig", "alg": "RS256"}]},
        }
        if self.path not in documents:
            self.send_error(404)
            return
        body = json.dumps(documents[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@contextlib.contextmanager
def serve(port: int = 0, key: rsa.RSAPrivateKey | None = None) -> Iterator[str]:
    """Serves the discovery document and JWKS on 127.0.0.1; yields the discovery document's URL."""
    server = ThreadingHTTPServer(("127.0.0.1", port), _Provider)
    server.signing_key = key or _signing_key()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/.well-known/openid-configuration"
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    port, key_file = int(sys.argv[1]), Path(sys.argv[2])
    new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file.write_bytes(
        new_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with serve(port, new_key):
        threading.Event().wait()
