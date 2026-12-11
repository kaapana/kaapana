"""
Behavioral tests for configure_realm.py.

The setup job authenticates as the kaapana-admin client (client_credentials) and
runs a full, idempotent realm configuration. The unit-testable surface covers
the kaapana-service role set, the retry behaviour on 403 responses and the
brute force settings sent to the kaapana and master realms.
No live Keycloak needed.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_configure_realm.py
"""

import os
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

# Set required env vars before module-level code in configure_realm runs
os.environ.setdefault("DEV_MODE", "false")

FILES_DIR = Path(__file__).resolve().parent.parent / "docker" / "files"
sys.path.insert(0, str(FILES_DIR))

# Stub local modules not installed in the test environment
sys.modules.setdefault("KeycloakHelper", MagicMock())
sys.modules.setdefault("logger", MagicMock())

import configure_realm as cr  # noqa: E402


def test_service_account_roles_are_minimal():
    assert cr._SERVICE_ACCOUNT_ROLES == [
        "manage-users",
        "query-users",
        "query-groups",
        "view-realm",
    ]


def test_service_account_roles_exclude_manage_clients():
    # kaapana-service is the weak runtime client; it must not be able to manage clients.
    assert "manage-clients" not in cr._SERVICE_ACCOUNT_ROLES


def test_fallback_helpers_removed():
    # The fallback path was replaced by the admin-client / two-job design.
    for name in (
        "_run_fallback",
        "_update_oidc_client_secret",
        "_reset_system_user_password",
        "_service_client_functional",
        "_get_service_token",
    ):
        assert not hasattr(cr, name), f"{name} must be removed from configure_realm.py"


def _http_error(status):
    err = requests.exceptions.HTTPError()
    err.response = type("_Resp", (), {"status_code": status})()
    return err


def test_setup_with_retries_recovers_from_403():
    # 403 = admin API not ready right after realm creation (cold-start race).
    calls = []

    def run():
        calls.append(1)
        if len(calls) == 1:
            raise _http_error(403)

    cr._setup_with_retries(run, max_retries=3, base_delay=0, sleep=lambda _s: None)
    assert len(calls) == 2


def test_setup_with_retries_recovers_from_connection_error():
    calls = []

    def run():
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError()

    cr._setup_with_retries(run, max_retries=3, base_delay=0, sleep=lambda _s: None)
    assert len(calls) == 2


def test_setup_with_retries_recovers_from_5xx():
    calls = []

    def run():
        calls.append(1)
        if len(calls) == 1:
            raise _http_error(503)

    cr._setup_with_retries(run, max_retries=3, base_delay=0, sleep=lambda _s: None)
    assert len(calls) == 2


def test_setup_with_retries_does_not_retry_on_400():
    # A genuine client error must surface immediately, not be retried away.
    def run():
        raise _http_error(400)

    with pytest.raises(requests.exceptions.HTTPError):
        cr._setup_with_retries(run, max_retries=3, base_delay=0, sleep=lambda _s: None)


# --- Brute force detection reaches the kaapana and master realms ---------------

REALM_OBJECTS_DIR = (
    Path(__file__).resolve().parent.parent / "keycloak-setup-chart" / "realm_objects"
)
BRUTE_FORCE_ON = {"bruteForceProtected": True, "permanentLockout": False}
AUTH_URL = "https://keycloak.example/auth/admin/realms/"


@pytest.fixture
def run_setup(tmp_path, monkeypatch):
    """Run _run_setup against a fake helper with the chart's realm objects."""
    for src in REALM_OBJECTS_DIR.glob("*.json"):
        # Dummy numbers stand in for the {{ .Values... }} placeholders tpl fills.
        text = re.sub(r"\{\{[^}]*\}\}", "1", src.read_text(encoding="utf-8"))
        (tmp_path / src.name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(cr, "REALM_OBJECTS_ROOT_DIR", tmp_path)
    for var in ("SYSTEM_USER_PASSWORD", "KEYCLOAK_SERVICE_CLIENT_SECRET"):
        monkeypatch.setenv(var, "dummy")

    def run(dev_mode):
        monkeypatch.setattr(cr, "DEV_MODE", dev_mode)
        keycloak = MagicMock(auth_url=AUTH_URL)
        cr._run_setup(keycloak, "oidc-secret", "init-password")
        return keycloak

    return run


def _master_calls(keycloak):
    return [
        c
        for c in keycloak.make_authorized_request.call_args_list
        if c.args[0].startswith(AUTH_URL + "master")
    ]


@pytest.mark.parametrize("dev_mode", ["false", "true"])
def test_kaapana_realm_gets_brute_force_detection(run_setup, dev_mode):
    keycloak = run_setup(dev_mode)
    keycloak.post_realm.assert_called_once()
    payload = keycloak.post_realm.call_args.args[0]
    assert payload["realm"] == "kaapana"
    assert BRUTE_FORCE_ON.items() <= payload.items()
    # DEV_MODE relaxes only the password policy, never brute force detection.
    assert (payload["passwordPolicy"] == "") == (dev_mode == "true")


@pytest.mark.parametrize("dev_mode", ["false", "true"])
def test_master_realm_gets_one_put_with_brute_force_detection(run_setup, dev_mode):
    keycloak = run_setup(dev_mode)
    calls = _master_calls(keycloak)
    assert len(calls) == 1, "expected exactly one request to the master realm"
    call = calls[0]
    assert call.args[0] == AUTH_URL + "master"
    assert call.args[1] is requests.put, "the master realm exists; never POST it"
    payload = call.kwargs["payload"]
    assert payload["realm"] == "master"
    assert BRUTE_FORCE_ON.items() <= payload.items()
