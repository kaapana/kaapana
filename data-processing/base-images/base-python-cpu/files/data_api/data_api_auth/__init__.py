"""Authentication and authorization for the Kaapana data layer (data-api, storage-api).

Token verification needs PyJWT and lives in `data_api_auth.verify`; this top level stays importable without it.
"""

from data_api_auth.permissions import (
    Caller,
    Forbidden,
    Right,
    caller_from_claims,
    extract_token,
    parse_project_header,
    require,
    resolve_scope,
)

__all__ = [
    "Caller",
    "Forbidden",
    "Right",
    "caller_from_claims",
    "extract_token",
    "parse_project_header",
    "require",
    "resolve_scope",
]
