"""Keycloak access-token verification against the realm's JWKS. Needs the `auth` extra (PyJWT)."""

import ssl

import httpx
import jwt


class InvalidToken(Exception):
    """The token cannot be trusted; services answer 401."""


class TokenVerifier:
    def __init__(self, *, issuer: str, jwks_uri: str, audience: str, ssl_context: ssl.SSLContext | None = None):
        self._issuer = issuer
        self._audience = audience
        self._jwks = jwt.PyJWKClient(jwks_uri, ssl_context=ssl_context)

    @classmethod
    def from_openid_configuration(cls, url: str, *, audience: str, ca_file: str | None = None) -> "TokenVerifier":
        ssl_context = ssl.create_default_context(cafile=ca_file)
        response = httpx.get(url, verify=ssl_context)
        response.raise_for_status()
        config = response.json()
        return cls(issuer=config["issuer"], jwks_uri=config["jwks_uri"], audience=audience, ssl_context=ssl_context)

    def verify(self, token: str) -> dict:
        """Return the claims of a valid token. Fetches the JWKS (blocking) when the cached set has expired."""
        try:
            signing_key = self._jwks.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                key=signing_key.key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iss", "sub"]},
            )
        except jwt.PyJWTError as e:
            raise InvalidToken(str(e)) from e
