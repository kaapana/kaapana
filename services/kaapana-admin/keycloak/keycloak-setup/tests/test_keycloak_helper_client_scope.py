"""
KeycloakHelper.ensure_default_client_scope adds one default client scope to a client.

Since Keycloak 26.8.2 the Admin REST API requires the kc-admin-api scope, so the
setup assigns it to the Kaapana clients that call the Admin API.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_keycloak_helper_client_scope.py
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

HELPER = Path(__file__).resolve().parent.parent / "docker" / "files" / "KeycloakHelper.py"
AUTH_URL = "https://keycloak.example/auth/admin/realms/"

# Stub the logger the helper imports.
sys.modules.setdefault("logger", MagicMock())


@pytest.fixture
def helper():
    spec = importlib.util.spec_from_file_location("_keycloak_setup_helper_client_scope", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    helper = object.__new__(module.KeycloakHelper)
    helper.auth_url = AUTH_URL
    return helper


def _fake_api(helper, clients, assigned):
    """Answer the helper's GETs from the given data and record every call."""
    calls = []
    responses = {
        AUTH_URL + "master/clients?clientId=kaapana-admin": clients,
        AUTH_URL + "master/clients/client-uuid/default-client-scopes": assigned,
        AUTH_URL + "master/client-scopes": [
            {"id": "basic-id", "name": "basic"},
            {"id": "scope-id", "name": "kc-admin-api"},
        ],
    }

    def request(url, request=requests.post, payload=None, **kwargs):
        calls.append((url, request))
        return MagicMock(json=MagicMock(return_value=responses.get(url)))

    helper.make_authorized_request = request
    return calls


def test_assigns_missing_scope(helper):
    calls = _fake_api(helper, clients=[{"id": "client-uuid"}], assigned=[{"name": "basic"}])

    helper.ensure_default_client_scope("kaapana-admin", "kc-admin-api", realm="master")

    assert calls[-1] == (AUTH_URL + "master/clients/client-uuid/default-client-scopes/scope-id", requests.put)


def test_keeps_assigned_scope(helper):
    calls = _fake_api(helper, clients=[{"id": "client-uuid"}], assigned=[{"name": "kc-admin-api"}])

    helper.ensure_default_client_scope("kaapana-admin", "kc-admin-api", realm="master")

    assert all(method is requests.get for _, method in calls)


def test_unknown_client_fails(helper):
    _fake_api(helper, clients=[], assigned=[])

    with pytest.raises(ValueError, match="kaapana-admin"):
        helper.ensure_default_client_scope("kaapana-admin", "kc-admin-api", realm="master")
