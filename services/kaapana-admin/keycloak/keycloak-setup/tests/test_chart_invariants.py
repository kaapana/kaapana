"""
Structural guards for the Keycloak bootstrap + setup charts.

Scope: chart structure, file presence, and Helm template / source content only.
These guards catch configuration regressions that would silently break a
deploy — missing files, wrong annotations, forbidden env vars in Helm
template files. They do NOT prove correct runtime behaviour; use the unit tests
below for that:

  keycloak-setup/tests/test_bootstrap_admin_client.py
  keycloak-setup/tests/test_configure_realm.py
  keycloak-setup/tests/test_keycloak_helper_password_reset.py
  services/data-separation/access-information-interface/docker/backend/files/tests/test_keycloak_helper.py
  services/base/kaapana-backend/docker/files/tests/test_user_service.py

No cluster, no Keycloak, no network required.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_chart_invariants.py
"""

import json
import re
from pathlib import Path

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "platforms").is_dir() and (parent / "services").is_dir():
            return parent
    raise RuntimeError("repo root not found")


ROOT = _repo_root()

KEYCLOAK_SETUP = ROOT / "services/kaapana-admin/keycloak/keycloak-setup"
SETUP_CHART = KEYCLOAK_SETUP / "keycloak-setup-chart"
BOOTSTRAP_CHART = KEYCLOAK_SETUP / "keycloak-bootstrap-chart"
DOCKER_FILES = KEYCLOAK_SETUP / "docker/files"

SETUP_JOB = SETUP_CHART / "templates/keycloak-setup-job.yaml"
BOOTSTRAP_JOB = BOOTSTRAP_CHART / "templates/keycloak-bootstrap-job.yaml"
ADMIN_PASSWORD_SECRET = BOOTSTRAP_CHART / "templates/kaapana-admin-password.yaml"

# Rotating secrets: regenerated per deploy, the setup job re-syncs them into Keycloak.
ROTATING_SECRET_TEMPLATES = [
    SETUP_CHART / "templates/kaapana-service-password.yaml",
    SETUP_CHART / "templates/system-user-password.yaml",
]

RUNTIME_TEMPLATES = [
    ROOT / p
    for p in [
        "services/base/kaapana-backend/kaapana-backend-chart/templates/deployment.yaml",
        "services/data-separation/access-information-interface/access-information-interface-chart/templates/deployment.yaml",
        "services/data-separation/access-information-interface/access-information-interface-chart/templates/init_project.yaml",
        "services/data-separation/project-namespace/project-namespace-chart/templates/create-project-user.yaml",
    ]
]

KEYCLOAK_HELPER_SOURCES = [
    ROOT / p
    for p in [
        "services/data-separation/access-information-interface/docker/backend/files/app/keycloak_helper.py",
        "services/data-separation/access-information-interface/docker/init-project/files/KeycloakHelper.py",
        "services/data-separation/project-namespace/docker/files/KeycloakHelper.py",
    ]
]


def _read(path: Path) -> str:
    assert path.is_file(), f"expected file is missing: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


# --- Chart structure ----------------------------------------------------------


@pytest.mark.parametrize("job", [SETUP_JOB, BOOTSTRAP_JOB], ids=lambda p: p.name)
def test_jobs_have_no_helm_hook(job):
    text = _read(job)
    assert "helm.sh/hook" not in text, (
        f"{job.name} must be a plain Job, not a helm hook — a hook blocks helm "
        "install while waiting on Keycloak cold-boot, causing a timeout."
    )


def test_services_namespace_includes_service_password_chart():
    text = _read(
        ROOT
        / "platforms/kaapana-platform-chart/deps/services-namespace/requirements.yaml"
    )
    assert "kaapana-service-password-chart" in text, (
        "kaapana-service-password-chart must be a dependency of the "
        "services-namespace, otherwise the services-namespace secret is never created."
    )


def test_admin_chart_includes_bootstrap_chart():
    text = _read(ROOT / "platforms/kaapana-admin-chart/requirements.yaml")
    assert "keycloak-bootstrap-chart" in text, (
        "keycloak-bootstrap-chart must be a dependency of the kaapana-admin chart, "
        "otherwise the kaapana-admin client is never created."
    )


def test_configmap_references_kaapana_service_json():
    text = _read(SETUP_CHART / "templates/realm-objects-configmap.yaml")
    assert "kaapana-service.json" in text, (
        "realm-objects-configmap must mount kaapana-service.json, otherwise "
        "configure_realm.py raises FileNotFoundError at runtime."
    )


def test_kaapana_service_realm_object_exists():
    path = SETUP_CHART / "realm_objects/kaapana-service.json"
    assert path.is_file(), f"missing realm object: {path.relative_to(ROOT)}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.get("clientId") == "kaapana-service"
    assert data.get("serviceAccountsEnabled") is True


# --- Brute force detection in the kaapana and master realms --------------------

BRUTE_FORCE_FIELDS = {
    "bruteForceProtected",
    "permanentLockout",
    "maxSecondaryAuthFailures",
    "failureFactor",
    "waitIncrementSeconds",
    "maxFailureWaitSeconds",
    "maxDeltaTimeSeconds",
    "quickLoginCheckMilliSeconds",
    "minimumQuickLoginWaitSeconds",
    "bruteForceStrategy",
}
REALM_OBJECTS = ["kaapana-realm.json", "master-realm.json"]
_PLACEHOLDER = re.compile(r"\{\{\s*\.Values\.([\w.]+)\s*\}\}")


def _realm_object(name: str) -> dict:
    # Dummy numbers stand in for the {{ .Values... }} placeholders that tpl fills.
    text = _read(SETUP_CHART / "realm_objects" / name)
    return json.loads(_PLACEHOLDER.sub("1", text))


@pytest.mark.parametrize("name", REALM_OBJECTS)
def test_realm_object_is_rendered_by_configmap(name):
    text = _read(SETUP_CHART / "templates/realm-objects-configmap.yaml")
    assert f'tpl (.Files.Get "realm_objects/{name}") .' in text, (
        f"realm-objects-configmap must render {name} with tpl, otherwise the "
        "setup job finds no file or unrendered placeholders."
    )


@pytest.mark.parametrize("name", REALM_OBJECTS)
def test_realm_object_turns_on_temporary_lockout(name):
    data = _realm_object(name)
    assert BRUTE_FORCE_FIELDS <= data.keys(), f"{name} misses brute force fields"
    assert data["bruteForceProtected"] is True
    # Either would lock a user for good; platform services that log in with a
    # password would stop until an admin unlocks their user.
    assert data["permanentLockout"] is False
    assert data["maxSecondaryAuthFailures"] == 0


def test_master_realm_object_holds_only_brute_force_settings():
    # configure_realm.py PUTs this file to the master realm; Keycloak changes
    # every field sent, so anything else here would overwrite master settings.
    assert _realm_object("master-realm.json").keys() == {"realm"} | BRUTE_FORCE_FIELDS
    assert _realm_object("master-realm.json")["realm"] == "master"


def test_brute_force_settings_match_in_both_realms():
    # Same literal or same chart value per field, so values.yaml sets both realms.
    raw = [
        dict(
            re.findall(
                r'^\s*"(\w+)"\s*:\s*(.*?),?\s*$',
                _read(SETUP_CHART / "realm_objects" / name),
                re.M,
            )
        )
        for name in REALM_OBJECTS
    ]
    kaapana, master = ({f: r.get(f) for f in BRUTE_FORCE_FIELDS} for r in raw)
    assert kaapana == master


def _yaml_value_paths(text: str) -> set:
    """Dotted paths of the keys that carry a value, from indentation alone."""
    paths, stack = set(), []
    for line in text.splitlines():
        m = re.match(r"^(\s*)([\w-]+):\s*([^#\s]?)", line)
        if not m:
            continue
        indent, key, value = len(m.group(1)), m.group(2), m.group(3)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        if value:
            paths.add(".".join(k for _, k in stack))
    return paths


def test_realm_object_values_are_defined():
    values = _yaml_value_paths(_read(SETUP_CHART / "values.yaml"))
    for name in REALM_OBJECTS:
        for ref in _PLACEHOLDER.findall(_read(SETUP_CHART / "realm_objects" / name)):
            assert ref in values, (
                f"values.yaml lacks {ref}; helm would render '<no value>' into "
                f"{name} and the setup job would fail to parse it."
            )


def test_keycloak_allows_parallel_logins_of_one_user():
    # Without it, brute force detection refuses a login while another login of the
    # same user is in progress, and services sharing the system user get random 400s.
    text = _read(
        ROOT / "services/kaapana-admin/keycloak/keycloak-chart/templates/deployment.yaml"
    )
    container = text.split("- name: keycloak-container", 1)[1]
    assert re.search(
        r"- name: KC_SPI_BRUTE_FORCE_PROTECTOR__DEFAULT_BRUTE_FORCE_DETECTOR__"
        r'ALLOW_CONCURRENT_REQUESTS\n\s*value: "true"',
        container,
    )


# --- Secret persistence: only kaapana-admin-password is persisted -------------


def test_admin_password_secret_has_resource_policy_keep():
    text = _read(ADMIN_PASSWORD_SECRET)
    assert "helm.sh/resource-policy: keep" in text, (
        "kaapana-admin-password is the only persisted credential and must carry "
        "resource-policy: keep so it survives helm uninstall."
    )


def test_admin_password_secret_lookup_uses_admin_namespace():
    text = _read(ADMIN_PASSWORD_SECRET)
    assert ".Values.global.admin_namespace" in text, (
        "kaapana-admin-password lookup must use .Values.global.admin_namespace — "
        "the release namespace differs from the admin resource namespace."
    )
    assert (
        ".Release.Namespace" not in text
    ), "kaapana-admin-password must not use .Release.Namespace in the lookup."


@pytest.mark.parametrize("template", ROTATING_SECRET_TEMPLATES, ids=lambda p: p.name)
def test_rotating_secrets_are_not_persisted(template):
    text = _read(template)
    assert "helm.sh/resource-policy: keep" not in text, (
        f"{template.name} must NOT carry resource-policy: keep — it is regenerated "
        "per deploy and re-synced into Keycloak by the setup job (no drift)."
    )


# --- Admin password only in the bootstrap job, never in the setup job ----------


def test_bootstrap_job_carries_admin_password():
    text = _read(BOOTSTRAP_JOB)
    assert (
        "credentials_keycloak_admin_password" in text
    ), "bootstrap job needs the admin password for the initial bootstrap."
    assert (
        "KAAPANA_ADMIN_CLIENT_SECRET" in text
    ), "bootstrap job must mount the kaapana-admin client secret."


def test_setup_job_has_no_admin_password():
    text = _read(SETUP_JOB)
    assert "credentials_keycloak_admin_password" not in text, (
        "setup job must NOT receive the admin password — it authenticates as the "
        "kaapana-admin client (client_credentials)."
    )
    assert (
        "KEYCLOAK_PASSWORD" not in text
    ), "setup job must not carry KEYCLOAK_PASSWORD."
    assert (
        "KAAPANA_ADMIN_CLIENT_SECRET" in text
    ), "setup job must authenticate via the kaapana-admin client secret."


# --- configure_realm.py authenticates as kaapana-admin (no admin password) -----


def test_configure_realm_uses_kaapana_admin_client_credentials():
    text = _read(DOCKER_FILES / "configure_realm.py")
    assert "from_client_credentials" in text and '"kaapana-admin"' in text, (
        "configure_realm.py must authenticate as the kaapana-admin client via "
        "client_credentials."
    )
    assert (
        "from_admin_password" not in text
    ), "configure_realm.py must not use the admin password grant."
    # The kaapana-service role set (without manage-clients) is asserted behaviorally
    # in test_configure_realm.py::test_service_account_roles_exclude_manage_clients.


def test_bootstrap_script_is_admin_client_first():
    text = _read(DOCKER_FILES / "bootstrap_admin_client.py")
    assert (
        "_admin_client_functional" in text
    ), "bootstrap must check the admin client first (skip when it already works)."
    assert (
        "from_admin_password" in text
    ), "bootstrap must fall back to the admin password when the client is missing."


# --- Setup job must fail loudly, not hang forever (M3) ------------------------


def test_setup_job_has_active_deadline():
    text = _read(SETUP_JOB)
    assert "activeDeadlineSeconds" in text, (
        "keycloak-setup Job must set activeDeadlineSeconds so it fails loudly "
        "instead of retrying its Pods forever when the bootstrap never produces "
        "a working kaapana-admin client."
    )


def test_wait_for_admin_client_is_bounded():
    text = _read(DOCKER_FILES / "wait_for_admin_client.py")
    assert "while True" not in text, (
        "wait_for_admin_client must not loop unbounded — a failed bootstrap would "
        "hang the setup Pod in Init forever."
    )
    assert "sys.exit(1)" in text, (
        "wait_for_admin_client must exit non-zero once the admin client never "
        "becomes ready, so the Pod fails visibly instead of staying in Init."
    )


# --- configure_realm must not leak the init password into logs (m1) -----------


def test_configure_realm_does_not_log_passwords():
    text = _read(DOCKER_FILES / "configure_realm.py")
    offending = [
        line.strip()
        for line in text.splitlines()
        if "logger." in line and "password=}" in line
    ]
    assert not offending, (
        'configure_realm.py must not log passwords — the f"{var=}" debug form '
        f"leaks the value into the setup-job logs: {offending}"
    )


# --- Migration script: minimal roles, no manage-clients -----------------------


# --- KeycloakHelper copies must not use password grant or master realm --------


@pytest.mark.parametrize("source", KEYCLOAK_HELPER_SOURCES, ids=lambda p: p.parent.name)
def test_keycloak_helpers_do_not_use_admin_credentials(source):
    text = _read(source)
    assert (
        '"grant_type": "password"' not in text
    ), f"{source.name} must not use the password grant."
    assert (
        "realms/master" not in text
    ), f"{source.name} must not authenticate against the master realm."
    assert (
        "KEYCLOAK_USER" not in text and "KEYCLOAK_PASSWORD" not in text
    ), f"{source.name} must not read admin credentials from env."
    assert (
        "master_access_token" not in text
    ), f"{source.name} must not use master_access_token — use service_access_token."


# --- Runtime templates must not carry admin credentials -----------------------


@pytest.mark.parametrize(
    "template",
    RUNTIME_TEMPLATES,
    ids=lambda p: str(p.parent.parent.name) + "/" + p.name,
)
def test_runtime_templates_drop_admin_password(template):
    text = _read(template)
    assert (
        "KEYCLOAK_ADMIN_PASSWORD" not in text
    ), f"{template.name} must not inject KEYCLOAK_ADMIN_PASSWORD."
    assert (
        "credentials_keycloak_admin_password" not in text
    ), f"{template.name} must not reference the admin password helm value."
    assert (
        "kaapana-service-password" in text
    ), f"{template.name} must mount the kaapana-service-password secret."


# --- Keycloak LDAP egress: the policy must select the pods the deployment creates --


def test_keycloak_ldap_egress_policy_targets_the_keycloak_pods():
    # This policy is Keycloak's only way to reach an external LDAP server.
    # A mismatch with the pod labels, the site value or the LDAP ports fails silently
    # at the site, so the test checks all three.
    chart = ROOT / "services/kaapana-admin/keycloak/keycloak-chart"
    policy = _read(chart / "templates/network_policy.yaml")
    deployment = _read(chart / "templates/deployment.yaml")
    assert "kind: NetworkPolicy" in policy and "- Egress" in policy
    for label in (
        "app.kubernetes.io/name: keycloak",
        "app.kubernetes.io/component: keycloak",
    ):
        assert label in deployment and label in policy, f"pod selector misses {label}"
    assert "range .Values.global.keycloak_ldap_egress_cidrs" in policy
    assert "port: 389" in policy and "port: 636" in policy
    assert "keycloak_ldap_egress_cidrs: []" in _read(
        ROOT / "platforms/kaapana-admin-chart/values.yaml"
    ), "kaapana-admin-chart must declare the value so a site can set it"


# --- Keycloak LDAP CA: the CA bundle reaches the truststore only when it is set ---


def test_keycloak_ldap_ca_reaches_the_truststore_only_when_set():
    # If the CA is not mounted or not in KC_TRUSTSTORE_PATHS, LDAPS fails at the site.
    # Without the value, the Keycloak deployment must stay exactly as before.
    chart = ROOT / "services/kaapana-admin/keycloak/keycloak-chart"
    secret = _read(chart / "templates/ldap_ca_secret.yaml")
    deployment = _read(chart / "templates/deployment.yaml")
    gate = "{{- if .Values.global.keycloak_ldap_ca }}"
    assert secret.startswith(gate), "the Secret must only render when the CA is set"
    assert "name: keycloak-ldap-ca" in secret and "ca.crt:" in secret
    assert (
        deployment.count(gate) == 3
    ), "env, volumeMount and volume must each be gated on the CA value"
    assert 'value: "/etc/keycloak-ldap-ca/ca.crt"' in deployment
    assert "mountPath: /etc/keycloak-ldap-ca" in deployment
    assert "secretName: keycloak-ldap-ca" in deployment
    assert 'keycloak_ldap_ca: ""' in _read(
        ROOT / "platforms/kaapana-admin-chart/values.yaml"
    ), "kaapana-admin-chart must declare the value so a site can set it"


# --- The kaapana client's ID token stays small ---------------------------------
# MinIO's console copies all ID-token claims into one browser cookie (at most 4 KB) and
# OpenSearch Dashboards keeps the ID token in its cookie; they read only the policy and
# opensearch rights. Every right and the project list stay in the access token.

RIGHTS_MAPPER = (
    ROOT
    / "services/kaapana-admin/keycloak/docker/rights-token-mapper/src/main/java"
    / "kaapana/keycloak/tokenmapper/AccessInformationPointRightsMapper.java"
)


def test_kaapana_client_id_token_carries_only_the_claims_logins_read():
    client = json.loads(_read(SETUP_CHART / "realm_objects/kaapana-client.json"))
    mappers = {m["name"]: m["config"] for m in client["protocolMappers"]}
    rights = mappers["access-information-point-rights-mapper"]
    projects = mappers["access-information-point-projects-mapper"]
    assert set(rights["id.token.claim.keys"].split(",")) == {"policy", "opensearch"}
    assert projects["id.token.claim"] == "false"
    assert rights["access.token.claim"] == projects["access.token.claim"] == "true"
    assert '"id.token.claim.keys"' in _read(
        RIGHTS_MAPPER
    ), "the rights mapper must read the config key the client sets"
