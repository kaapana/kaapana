"""
Behavioral tests for bootstrap_admin_client.py.

Guards the admin-client-first bootstrap: if the kaapana-admin client already
authenticates, the bootstrap is a no-op; otherwise it is created in the master
realm and granted the master 'admin' role. No live Keycloak: HTTP is mocked.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_bootstrap_admin_client.py
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

FILES_DIR = Path(__file__).resolve().parent.parent / "docker" / "files"
sys.path.insert(0, str(FILES_DIR))

# Stub local modules not installed in the test environment
sys.modules.setdefault("KeycloakHelper", MagicMock())
sys.modules.setdefault("logger", MagicMock())

import bootstrap_admin_client as boot  # noqa: E402

# --- _admin_client_functional -------------------------------------------------


def _token_resp(status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {"access_token": "token"}
    return resp


def test_admin_client_functional_true_on_200():
    with (
        patch.object(boot.requests, "post", return_value=_token_resp()) as mock_post,
        patch.object(boot.requests, "get", return_value=MagicMock(status_code=200)) as mock_get,
    ):
        assert boot._admin_client_functional("host", 443, "secret") is True

    mock_post.assert_called_once()
    _, kwargs = mock_post.call_args
    url = mock_post.call_args[0][0]
    data = kwargs["data"]
    assert data["grant_type"] == "client_credentials"
    assert data["client_id"] == "kaapana-admin"
    assert "/realms/master/protocol/openid-connect/token" in url

    # The token is checked against the Admin API, not only issued.
    mock_get.assert_called_once()
    assert mock_get.call_args[0][0] == "https://host:443/auth/admin/realms/master"
    assert mock_get.call_args.kwargs["headers"] == {"Authorization": "Bearer token"}


def test_admin_client_functional_false_when_admin_api_rejects_token():
    # Keycloak >= 26.8.2: a client without the kc-admin-api scope still gets a
    # token, but the Admin API rejects it. That client needs the repair path.
    with (
        patch.object(boot.requests, "post", return_value=_token_resp()),
        patch.object(boot.requests, "get", return_value=MagicMock(status_code=401)),
    ):
        assert boot._admin_client_functional("host", 443, "secret") is False


def test_admin_client_functional_false_on_401():
    resp = MagicMock()
    resp.status_code = 401
    with patch.object(boot.requests, "post", return_value=resp):
        assert boot._admin_client_functional("host", 443, "secret") is False


def test_admin_client_functional_false_on_exception():
    with patch.object(boot.requests, "post", side_effect=Exception("refused")):
        assert boot._admin_client_functional("host", 443, "secret") is False


def test_admin_client_functional_checks_the_given_client():
    with (
        patch.object(boot.requests, "post", return_value=_token_resp()) as mock_post,
        patch.object(boot.requests, "get", return_value=MagicMock(status_code=200)),
    ):
        assert boot._admin_client_functional("host", 443, "secret", "kaapana-admin-migration") is True

    assert mock_post.call_args.kwargs["data"]["client_id"] == "kaapana-admin-migration"


# --- _delete_migration_client -------------------------------------------------


def test_delete_migration_client_deletes_it():
    kc = MagicMock()
    kc.auth_url = "https://h:443/auth/admin/realms/"

    with patch.object(boot, "_get_master_client_uuid", return_value="migration-uuid") as lookup:
        boot._delete_migration_client(kc)

    lookup.assert_called_once_with(kc, "kaapana-admin-migration")
    kc.make_authorized_request.assert_called_once_with(
        "https://h:443/auth/admin/realms/master/clients/migration-uuid", boot.requests.delete
    )


def test_delete_migration_client_without_one_does_nothing():
    kc = MagicMock()

    with patch.object(boot, "_get_master_client_uuid", return_value=None):
        boot._delete_migration_client(kc)

    kc.make_authorized_request.assert_not_called()


# --- _create_admin_client -----------------------------------------------------


def test_create_admin_client_creates_and_grants_master_admin_role():
    kc = MagicMock()
    kc.auth_url = "https://h:443/auth/admin/realms/"

    sa_resp = MagicMock()
    sa_resp.json.return_value = {"id": "sa-user-id"}
    role_resp = MagicMock()
    role_resp.json.return_value = {"name": "admin", "id": "role-id"}

    def fake_request(url, request=None, *args, **kwargs):
        if url.endswith("service-account-user"):
            return sa_resp
        if url.endswith("master/roles/admin"):
            return role_resp
        return MagicMock()

    kc.make_authorized_request.side_effect = fake_request

    # Client missing on first lookup, present on the second (after creation).
    with patch.object(boot, "_get_master_client_uuid", side_effect=[None, "client-uuid"]):
        boot._create_admin_client(kc, "secret123")

    calls = kc.make_authorized_request.call_args_list
    urls = [c.args[0] for c in calls]

    # Client was created in the master realm with the persisted secret.
    create_calls = [c for c in calls if c.args[0].endswith("master/clients")]
    assert create_calls, "expected a POST to master/clients"
    assert any(len(c.args) >= 3 and c.args[2].get("secret") == "secret123" for c in create_calls)

    # master 'admin' realm role was assigned to the service account.
    assert any("master/users/sa-user-id/role-mappings/realm" in u for u in urls)

    # Without kc-admin-api the Admin API rejects the client's tokens.
    kc.ensure_default_client_scope.assert_called_once_with("kaapana-admin", "kc-admin-api", realm="master")


def test_create_admin_client_updates_existing_client():
    kc = MagicMock()
    kc.auth_url = "https://h:443/auth/admin/realms/"

    sa_resp = MagicMock()
    sa_resp.json.return_value = {"id": "sa-user-id"}
    role_resp = MagicMock()
    role_resp.json.return_value = {"name": "admin"}

    def fake_request(url, request=None, *args, **kwargs):
        if url.endswith("service-account-user"):
            return sa_resp
        if url.endswith("master/roles/admin"):
            return role_resp
        return MagicMock()

    kc.make_authorized_request.side_effect = fake_request

    with patch.object(boot, "_get_master_client_uuid", return_value="existing-uuid"):
        boot._create_admin_client(kc, "secret123")

    urls = [c.args[0] for c in kc.make_authorized_request.call_args_list]
    # Existing client is updated via its UUID, not created fresh.
    assert any(u.endswith("master/clients/existing-uuid") for u in urls)
    # A client created before Keycloak 26.8.2 gets the scope on repair.
    kc.ensure_default_client_scope.assert_called_once_with("kaapana-admin", "kc-admin-api", realm="master")


# --- _set_admin_password ------------------------------------------------------


def _kc_with_admin_user(users):
    """KeycloakHelper mock whose GET for the master admin user returns `users`."""
    kc = MagicMock()
    kc.auth_url = "https://h:443/auth/admin/realms/"
    users_resp = MagicMock()
    users_resp.json.return_value = users

    def fake_request(url, request=None, payload=None, *args, **kwargs):
        if "username=admin" in url:
            return users_resp
        return MagicMock()

    kc.make_authorized_request.side_effect = fake_request
    return kc


def _reset_calls(kc):
    return [
        c
        for c in kc.make_authorized_request.call_args_list
        if c.args[0].endswith("master/users/admin-id/reset-password")
    ]


def test_set_admin_password_temporary():
    # A temporary credential is what Keycloak 26 actually enforces on login.
    kc = _kc_with_admin_user([{"id": "admin-id"}])

    boot._set_admin_password(kc, "admin", "s3cret!", temporary=True)

    resets = _reset_calls(kc)
    assert resets, "expected a reset-password PUT for the master admin user"
    credential = resets[0].args[2]
    assert credential["type"] == "password"
    assert credential["temporary"] is True
    assert credential["value"] == "s3cret!"


def test_set_admin_password_permanent():
    # An operator-supplied password is applied permanently (not temporary).
    kc = _kc_with_admin_user([{"id": "admin-id"}])

    boot._set_admin_password(kc, "admin", "s3cret!", temporary=False)

    resets = _reset_calls(kc)
    assert resets, "expected a reset-password PUT for the master admin user"
    assert resets[0].args[2]["temporary"] is False


def test_set_admin_password_skips_when_no_admin_user():
    # No master admin user (e.g. DEV_MODE installs): skip gracefully, no reset.
    kc = _kc_with_admin_user([])

    boot._set_admin_password(kc, "admin", "s3cret!", temporary=True)

    assert kc.make_authorized_request.call_count == 1, "only the lookup GET, no reset"


# --- main ---------------------------------------------------------------------


def _run_main(monkeypatch, functional, admin_password="new-pw", delete_error=None, admin_login_error=None):
    """Run main() with mocked Keycloak calls.

    ``functional`` maps a client ID to the results of its successive
    _admin_client_functional checks; an unexpected extra check fails the test.
    A login returns "<client ID>-session" or "admin-password-session".
    """
    monkeypatch.setenv("KEYCLOAK_HOST", "host")
    monkeypatch.setenv("KAAPANA_ADMIN_CLIENT_SECRET", "secret")
    monkeypatch.setenv("KEYCLOAK_USER", "admin")
    monkeypatch.setenv("KEYCLOAK_PASSWORD", admin_password)
    monkeypatch.setenv("KAAPANA_ADMIN_PASSWORD_TEMPORARY", "true")

    checks = {client_id: iter(results) for client_id, results in functional.items()}

    def fake_functional(host, port, secret, client_id="kaapana-admin"):
        return next(checks[client_id])

    helper = MagicMock()
    helper.from_client_credentials.side_effect = lambda client_id, *args, **kwargs: f"{client_id}-session"
    if admin_login_error:
        helper.from_admin_password.side_effect = admin_login_error
    else:
        helper.from_admin_password.return_value = "admin-password-session"
    mocks = MagicMock(helper=helper)
    mocks.delete.side_effect = delete_error

    with patch.multiple(
        boot,
        KeycloakHelper=helper,
        _admin_client_functional=fake_functional,
        _create_admin_client=mocks.create,
        _delete_migration_client=mocks.delete,
        _set_admin_password=mocks.set_password,
    ):
        return boot.main(), mocks


def test_main_repairs_kaapana_admin_with_the_migration_client(monkeypatch):
    # Upgrade from 0.7: kaapana-admin lacks the kc-admin-api scope and the new random
    # admin password does not match the old one, but the migration client works.
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [False, True], "kaapana-admin-migration": [True]})

    assert rc == 0
    m.create.assert_called_once_with("kaapana-admin-migration-session", "secret")
    m.helper.from_admin_password.assert_not_called()
    # Cleanup and password go through the repaired client, not the temporary one.
    m.delete.assert_called_once_with("kaapana-admin-session")
    m.set_password.assert_called_once_with("kaapana-admin-session", "admin", "new-pw", True)


def test_main_repair_needs_no_admin_password(monkeypatch):
    rc, m = _run_main(
        monkeypatch, {"kaapana-admin": [False, True], "kaapana-admin-migration": [True]}, admin_password=""
    )

    assert rc == 0
    m.create.assert_called_once()
    m.delete.assert_called_once()
    m.set_password.assert_not_called()


def test_main_fails_when_repaired_client_still_cannot_use_the_admin_api(monkeypatch):
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [False, False], "kaapana-admin-migration": [True]})

    assert rc == 1
    # The migration client stays for the job's next attempt.
    m.delete.assert_not_called()
    m.set_password.assert_not_called()


def test_main_with_working_client_deletes_leftover_migration_client(monkeypatch):
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [True]})

    assert rc == 0
    m.create.assert_not_called()
    m.delete.assert_called_once_with("kaapana-admin-session")
    m.set_password.assert_called_once_with("kaapana-admin-session", "admin", "new-pw", True)


def test_main_falls_back_to_the_admin_password(monkeypatch):
    # Fresh install: neither client exists yet.
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [False, True], "kaapana-admin-migration": [False]})

    assert rc == 0
    m.create.assert_called_once_with("admin-password-session", "secret")
    m.set_password.assert_called_once_with("kaapana-admin-session", "admin", "new-pw", True)


def test_main_fails_with_wrong_admin_password(monkeypatch):
    rc, m = _run_main(
        monkeypatch,
        {"kaapana-admin": [False], "kaapana-admin-migration": [False]},
        admin_login_error=Exception("401 Unauthorized"),
    )

    assert rc == 1
    m.create.assert_not_called()


def test_main_fails_without_any_credential(monkeypatch):
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [False], "kaapana-admin-migration": [False]}, admin_password="")

    assert rc == 1
    m.helper.from_admin_password.assert_not_called()
    m.create.assert_not_called()


def test_main_fails_when_migration_client_cannot_be_deleted(monkeypatch):
    rc, m = _run_main(monkeypatch, {"kaapana-admin": [True]}, delete_error=Exception("503"))

    assert rc == 1
    m.set_password.assert_not_called()
