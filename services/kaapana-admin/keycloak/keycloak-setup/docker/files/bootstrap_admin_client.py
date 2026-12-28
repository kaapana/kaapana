"""
Bootstrap of the kaapana-admin Keycloak client (master realm) and (re)setting of
the master-realm admin password.

Every deploy hands this job a desired admin password (``KEYCLOAK_PASSWORD``) and
the kaapana-admin client secret (``KAAPANA_ADMIN_CLIENT_SECRET``).

What it expects (env):
  ``KEYCLOAK_HOST`` / ``KEYCLOAK_HTTPS_PORT`` - the Keycloak address.
  ``KAAPANA_ADMIN_CLIENT_SECRET``            - the kaapana-admin client secret.
  ``KEYCLOAK_USER`` / ``KEYCLOAK_PASSWORD``  - the master admin user and the
                                               password to apply to it.
  ``KAAPANA_ADMIN_PASSWORD_TEMPORARY``       - "true" marks the password as
                                               temporary (must be changed on the
                                               next login; used for generated
                                               passwords).

What it guarantees after a successful run:
  * the kaapana-admin client exists in the master realm with the given secret and
    the master 'admin' realm role (full admin rights), and it can use the Admin
    API, so the setup job and all later deploys authenticate via the client and
    never need the admin password;
  * the kaapana-admin-migration client no longer exists;
  * the master-realm admin user's password equals ``KEYCLOAK_PASSWORD``.

Behaviour:
  * Client already works -> no admin password required.
  * Client missing, stale or without Admin API access -> repair it with the
    kaapana-admin-migration client if that works, otherwise with the admin
    password. Without either this is impossible and the job fails with a clear
    error.
  * Then delete the kaapana-admin-migration client and, via kaapana-admin, reset
    the admin password to ``KEYCLOAK_PASSWORD``. If no password was supplied,
    only warn - the connection works, but running without a password is not the
    intended path.

The kaapana-admin-migration client exists only after an upgrade: when kaapanactl
deploys a new platform version, the keycloak chart's migration initContainer
creates it, with the kaapana-admin secret. A kaapana-admin client from Kaapana
0.7 lacks the kc-admin-api scope and only an admin can add it, while kaapanactl
sets a new admin password on every deploy.

The admin password never reaches the setup job nor any runtime pod.
"""

import logging
import os
import sys

import requests
from KeycloakHelper import KeycloakHelper
from logger import get_logger

logger = get_logger(__name__, logging.INFO)

ADMIN_CLIENT_ID = "kaapana-admin"
# Temporary admin client from the keycloak chart's migration initContainer.
MIGRATION_CLIENT_ID = "kaapana-admin-migration"
# Since Keycloak 26.8.2 the Admin REST API rejects tokens without this scope (401).
ADMIN_API_SCOPE = "kc-admin-api"

ADMIN_CLIENT_REPRESENTATION = {
    "clientId": ADMIN_CLIENT_ID,
    "enabled": True,
    "protocol": "openid-connect",
    "clientAuthenticatorType": "client-secret",
    "serviceAccountsEnabled": True,
    "publicClient": False,
    "standardFlowEnabled": False,
    "implicitFlowEnabled": False,
    "directAccessGrantsEnabled": False,
    "bearerOnly": False,
}


def _admin_client_functional(host: str, port: int, secret: str, client_id: str = ADMIN_CLIENT_ID) -> bool:
    """Return True if the master-realm client can already use the Admin API."""
    try:
        r = requests.post(
            f"https://{host}:{port}/auth/realms/master/protocol/openid-connect/token",
            verify=False,
            data={
                "client_id": client_id,
                "client_secret": secret,
                "grant_type": "client_credentials",
            },
            timeout=10,
        )
        if r.status_code != 200:
            return False
        # A token alone is not enough: a client created before Keycloak 26.8.2
        # lacks the kc-admin-api scope and gets 401 from the Admin API.
        r = requests.get(
            f"https://{host}:{port}/auth/admin/realms/master",
            verify=False,
            headers={"Authorization": f"Bearer {r.json()['access_token']}"},
            timeout=10,
        )
        if r.status_code != 200:
            logger.warning(f"{client_id} client authenticates, but the Admin API rejects it (HTTP {r.status_code}).")
            return False
        return True
    except Exception:
        return False


def _get_master_client_uuid(keycloak: KeycloakHelper, client_id: str = ADMIN_CLIENT_ID) -> str:
    clients = keycloak.make_authorized_request(keycloak.auth_url + "master/clients", requests.get).json()
    for client in clients:
        if client["clientId"] == client_id:
            return client["id"]
    return None


def _delete_migration_client(keycloak: KeycloakHelper) -> None:
    """Delete the kaapana-admin-migration client, if an upgrade left one."""
    client_uuid = _get_master_client_uuid(keycloak, MIGRATION_CLIENT_ID)
    if client_uuid:
        keycloak.make_authorized_request(keycloak.auth_url + f"master/clients/{client_uuid}", requests.delete)
        logger.info("Deleted the kaapana-admin-migration client.")


def _set_admin_password(keycloak: KeycloakHelper, username: str, password: str, temporary: bool) -> None:
    """Set the master-realm admin user's password.

    With ``temporary`` it must be changed on the next login; a temporary
    credential is what Keycloak 26 reliably enforces at the admin-console login
    (the UPDATE_PASSWORD required action is not honoured for this user).
    client_credentials flows are unaffected - service accounts authenticate
    independently of the admin user's login state.
    """
    base = keycloak.auth_url
    users = keycloak.make_authorized_request(base + f"master/users?username={username}&exact=true", requests.get).json()
    if not users:
        logger.warning("Master-realm admin user not found - skipping password set.")
        return
    user_id = users[0]["id"]
    keycloak.make_authorized_request(
        base + f"master/users/{user_id}/reset-password",
        requests.put,
        {"type": "password", "value": password, "temporary": temporary},
    )
    logger.info(
        "Master-realm admin password set (%s).",
        "temporary" if temporary else "permanent",
    )


def _create_admin_client(keycloak: KeycloakHelper, client_secret: str) -> None:
    """Create/update the kaapana-admin client and grant it the master 'admin' role."""
    payload = dict(ADMIN_CLIENT_REPRESENTATION, secret=client_secret)
    base = keycloak.auth_url  # https://host:port/auth/admin/realms/

    client_uuid = _get_master_client_uuid(keycloak)
    if client_uuid:
        logger.info("kaapana-admin client exists - updating secret.")
        keycloak.make_authorized_request(base + f"master/clients/{client_uuid}", requests.put, payload)
    else:
        logger.info("Creating kaapana-admin client in master realm.")
        keycloak.make_authorized_request(base + "master/clients", requests.post, payload)
        client_uuid = _get_master_client_uuid(keycloak)

    # Grant the master realm 'admin' role to the service account (full admin rights).
    service_account_user_id = keycloak.make_authorized_request(
        base + f"master/clients/{client_uuid}/service-account-user", requests.get
    ).json()["id"]
    admin_role = keycloak.make_authorized_request(base + "master/roles/admin", requests.get).json()
    keycloak.make_authorized_request(
        base + f"master/users/{service_account_user_id}/role-mappings/realm",
        requests.post,
        [admin_role],
    )
    keycloak.ensure_default_client_scope(ADMIN_CLIENT_ID, ADMIN_API_SCOPE, realm="master")


def main() -> int:
    logger.info("Starting kaapana-admin bootstrap ...")

    keycloak_host = os.environ["KEYCLOAK_HOST"]
    keycloak_port = int(os.getenv("KEYCLOAK_HTTPS_PORT", 443))
    admin_client_secret = os.environ["KAAPANA_ADMIN_CLIENT_SECRET"]
    admin_user = os.environ["KEYCLOAK_USER"]
    admin_password = os.getenv("KEYCLOAK_PASSWORD", "")
    temporary = os.getenv("KAAPANA_ADMIN_PASSWORD_TEMPORARY", "false").lower() == "true"

    def client_login(client_id: str) -> KeycloakHelper:
        # Both clients share the kaapana-admin secret.
        return KeycloakHelper.from_client_credentials(
            client_id,
            admin_client_secret,
            realm="master",
            keycloak_host=keycloak_host,
            keycloak_https_port=keycloak_port,
        )

    if _admin_client_functional(keycloak_host, keycloak_port, admin_client_secret):
        logger.info("kaapana-admin client already functional - no admin password needed to authenticate.")
    else:
        if _admin_client_functional(keycloak_host, keycloak_port, admin_client_secret, MIGRATION_CLIENT_ID):
            logger.info("kaapana-admin client not functional - repairing it with the kaapana-admin-migration client.")
            repairer = client_login(MIGRATION_CLIENT_ID)
        elif not admin_password:
            logger.error(
                "kaapana-admin client is not functional and no admin password was "
                "supplied - cannot bootstrap. Provide the current Keycloak admin "
                "password (on a migration this is your existing one)."
            )
            return 1
        else:
            logger.info("kaapana-admin client not functional - bootstrapping with the admin password.")
            try:
                repairer = KeycloakHelper.from_admin_password()
            except Exception as e:
                logger.error(
                    f"Admin authentication failed and the kaapana-admin client is missing "
                    f"or cannot use the Admin API: {e}. Check that the supplied password "
                    "matches the current Keycloak admin password: deploy with "
                    "--set-keycloak-admin-password and enter the current one."
                )
                return 1

        try:
            _create_admin_client(repairer, admin_client_secret)
        except Exception as e:
            logger.error(
                f"Could not create the kaapana-admin client: {e}. Check the Keycloak "
                "server logs and the admin user's permissions."
            )
            return 1
        if not _admin_client_functional(keycloak_host, keycloak_port, admin_client_secret):
            logger.error(
                "The kaapana-admin client was created, but still cannot use the Admin API. "
                "Check the Keycloak server logs."
            )
            return 1
        logger.info("kaapana-admin client bootstrapped.")

    keycloak = client_login(ADMIN_CLIENT_ID)
    try:
        _delete_migration_client(keycloak)
    except Exception as e:
        logger.error(f"Could not delete the temporary kaapana-admin-migration admin client: {e}.")
        return 1

    if not admin_password:
        logger.warning(
            "No admin password supplied, but the kaapana-admin client works. "
            "The connection is fine, but the admin password was NOT (re)set - "
            "this job is not meant to run without a password."
        )
        return 0
    try:
        _set_admin_password(keycloak, admin_user, admin_password, temporary)
    except Exception as e:
        logger.error(f"kaapana-admin client works, but applying the admin password failed: {e}.")
        return 1
    logger.info("Admin password (re)set via the kaapana-admin client.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
