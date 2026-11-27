import base64
import hashlib
import hmac
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from data_api_auth.verify import InvalidToken, TokenVerifier

ISSUER = "https://keycloak.example/auth/realms/kaapana"
AUDIENCE = "kaapana"
KID = "test-key"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_PEM = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
JWKS = {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())), "kid": KID, "use": "sig"}]}


def claims(**overrides):
    base = {"sub": "u1", "iss": ISSUER, "aud": AUDIENCE, "exp": int(time.time()) + 300}
    return {k: v for k, v in {**base, **overrides}.items() if v is not None}


def token(payload, *, key=KEY, kid=KID):
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


def hs256_signed_with_public_key(payload):
    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    signing_input = (
        b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": KID}).encode()) + b"." + b64(json.dumps(payload).encode())
    )
    return (signing_input + b"." + b64(hmac.new(PUBLIC_PEM, signing_input, hashlib.sha256).digest())).decode()


def verifier(monkeypatch, fetch=lambda self: JWKS):
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    return TokenVerifier(issuer=ISSUER, jwks_uri="https://keycloak.example/certs", audience=AUDIENCE)


def test_verify_returns_claims_of_valid_token(monkeypatch):
    assert verifier(monkeypatch).verify(token(claims()))["sub"] == "u1"


@pytest.mark.parametrize(
    ("raw", "cause"),
    [
        pytest.param(token(claims(exp=int(time.time()) - 60)), jwt.ExpiredSignatureError, id="expired"),
        pytest.param(token(claims(aud="other-client")), jwt.InvalidAudienceError, id="wrong_audience"),
        pytest.param(token(claims(iss="https://evil.example")), jwt.InvalidIssuerError, id="wrong_issuer"),
        pytest.param(token(claims(), kid="unknown"), jwt.PyJWKClientError, id="unknown_kid"),
        pytest.param(token(claims(), key=OTHER_KEY), jwt.InvalidSignatureError, id="foreign_key_signature"),
        pytest.param(hs256_signed_with_public_key(claims()), jwt.InvalidAlgorithmError, id="hs256_alg_confusion"),
        pytest.param(token(claims(sub=None)), jwt.MissingRequiredClaimError, id="missing_sub"),
        pytest.param("not-a-jwt", jwt.DecodeError, id="garbage"),
    ],
)
def test_verify_rejects(monkeypatch, raw, cause):
    with pytest.raises(InvalidToken) as excinfo:
        verifier(monkeypatch).verify(raw)
    assert isinstance(excinfo.value.__cause__, cause)


def test_verify_rejects_when_jwks_unreachable(monkeypatch):
    def unreachable(self):
        raise jwt.PyJWKClientConnectionError("connection refused")

    with pytest.raises(InvalidToken) as excinfo:
        verifier(monkeypatch, unreachable).verify(token(claims()))
    assert isinstance(excinfo.value.__cause__, jwt.PyJWKClientConnectionError)
