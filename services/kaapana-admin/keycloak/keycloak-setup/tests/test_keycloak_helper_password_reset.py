"""
Behavioral tests for KeycloakHelper.post_user(reset_password=True).

Services can log in with a freshly generated password before the setup job has
reset it in Keycloak. With brute force detection on, those failures would keep the
user locked after the reset, so the reset must clear them. Covers both copies of the
helper that reset passwords. No live Keycloak needed.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_keycloak_helper_password_reset.py
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

ROOT = Path(__file__).resolve().parents[5]
HELPERS = [
    ROOT / "services/kaapana-admin/keycloak/keycloak-setup/docker/files/KeycloakHelper.py",
    ROOT / "services/data-separation/project-namespace/docker/files/KeycloakHelper.py",
]

# Stub the logger modules the helper copies import, unless they are installed.
sys.modules.setdefault("logger", MagicMock())
if importlib.util.find_spec("kaapanapy") is None:
    sys.modules.setdefault("kaapanapy", MagicMock())
    sys.modules.setdefault("kaapanapy.logger", MagicMock())


def _helper(path: Path):
    """The real KeycloakHelper from `path`, without logging in to Keycloak."""
    name = "_keycloak_helper_" + path.parts[-4].replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    helper = object.__new__(module.KeycloakHelper)
    helper.auth_url = "https://keycloak.example/auth/admin/realms/"
    return helper


@pytest.mark.parametrize("path", HELPERS, ids=lambda p: p.parts[-4])
def test_password_reset_clears_login_failures(path):
    helper = _helper(path)
    calls = []

    def request(url, request=requests.post, payload=None, **kwargs):
        calls.append((url, request))
        return MagicMock(status_code=409 if request is requests.post else 204)

    helper.make_authorized_request = request
    helper.get_user_by_name = lambda name: {"id": "user-id", "username": name}

    helper.post_user(
        {"username": "system", "credentials": [{"type": "password", "value": "x"}]},
        reset_password=True,
    )

    base = helper.auth_url + "kaapana/"
    assert calls[-2:] == [
        (base + "users/user-id/reset-password", requests.put),
        (base + "attack-detection/brute-force/users/user-id", requests.delete),
    ]


@pytest.mark.parametrize("path", HELPERS, ids=lambda p: p.parts[-4])
def test_new_user_needs_no_clearing(path):
    helper = _helper(path)
    calls = []

    def request(url, request=requests.post, payload=None, **kwargs):
        calls.append((url, request))
        return MagicMock(status_code=201)

    helper.make_authorized_request = request
    helper.post_user({"username": "system"}, reset_password=True)

    assert calls == [(helper.auth_url + "kaapana/users", requests.post)]
