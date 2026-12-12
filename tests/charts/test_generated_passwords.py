"""
Every password the charts generate for a Keycloak user meets the kaapana realm's
password policy (kaapana#2537). Without dev_mode the policy is active, and Keycloak
refuses a password that misses one of its character classes, which fails
keycloak-setup or create-project-user.

kaapana-service-password.yaml draws its value the same way, but it is a client secret,
which the policy does not cover.

Renders each template's own generator lines many times with helm; skipped without the
helm binary.
"""

import re
import shutil
import subprocess
from base64 import b64decode
from pathlib import Path

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "platforms").is_dir() and (parent / "services").is_dir():
            return parent
    raise RuntimeError("repo root not found")


ROOT = _repo_root()
KEYCLOAK_SETUP_CHART = (
    ROOT / "services/kaapana-admin/keycloak/keycloak-setup/keycloak-setup-chart"
)
REALM = KEYCLOAK_SETUP_CHART / "realm_objects/kaapana-realm.json"
GENERATORS = [
    KEYCLOAK_SETUP_CHART / "templates/system-user-password.yaml",
    ROOT
    / "services/data-separation/project-namespace/project-namespace-chart"
    / "templates/project-user-secret.yaml",
]
# A generator without a guaranteed digit misses one about once in 140 draws, so 3000
# draws find it.
DRAWS = 3000

# Policy rules that say nothing about a freshly generated value.
NOT_ABOUT_THE_VALUE = {"notUsername", "passwordHistory"}
CHECKS = {
    "length": len,
    "digits": lambda p: sum(c.isdigit() for c in p),
    "upperCase": lambda p: sum(c.isupper() for c in p),
    "lowerCase": lambda p: sum(c.islower() for c in p),
    # Keycloak counts every character that is neither a letter nor a digit.
    "specialChars": lambda p: sum(not c.isalnum() for c in p),
}
_ASSIGNMENT = re.compile(r"^\s*\{\{-\s*\$(\w+)\s*:=.*\}\}\s*$")


def policy() -> dict[str, int]:
    # The realm file is a Helm template (tpl), not JSON: only its policy line is read.
    [text] = re.findall(
        r'^\s*"passwordPolicy"\s*:\s*"([^"]*)"', REALM.read_text(), flags=re.M
    )
    rules = dict(re.findall(r"(\w+)\(([^)]*)\)", text))
    unknown = set(rules) - NOT_ABOUT_THE_VALUE - set(CHECKS)
    assert not unknown, f"policy rules this test cannot check: {unknown}"
    required = {name: int(value) for name, value in rules.items() if name in CHECKS}
    # A policy taken from values reads as no rules here and would pass any password.
    assert required, f"no character rule found in the realm's policy: {text!r}"
    return required


def generator(template: Path) -> list[str]:
    """The run of variable assignments that ends with the one defining $password."""
    lines = template.read_text().splitlines()
    end = next(
        i
        for i, line in enumerate(lines)
        if re.match(r"^\s*\{\{-\s*\$password\s*:=", line)
    )
    start = end
    while start > 0 and _ASSIGNMENT.match(lines[start - 1]):
        start -= 1
    return lines[start : end + 1]


def draw(template: Path, tmp_path: Path) -> list[str]:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: probe\nversion: 0.0.0\n")
    body = "\n".join(generator(template))
    # helm only prints what parses as a manifest, so the draws go into a ConfigMap.
    (chart / "templates/probe.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
        f"{{{{- range $i := until {DRAWS} }}}}\n{body}\n"
        "  p{{ $i }}: {{ $password | b64enc | quote }}\n{{- end }}\n"
    )
    out = subprocess.run(
        ["helm", "template", str(chart)], check=True, capture_output=True, text=True
    ).stdout
    values = re.findall(r'^  p\d+: "([^"]*)"$', out, flags=re.M)
    return [b64decode(value).decode("utf-8") for value in values]


@pytest.mark.skipif(shutil.which("helm") is None, reason="needs the helm binary")
@pytest.mark.parametrize("template", GENERATORS, ids=lambda p: p.name)
def test_generated_passwords_meet_the_realm_policy(template, tmp_path):
    required = policy()
    passwords = draw(template, tmp_path)
    assert len(passwords) == DRAWS
    failing = [
        (rule, password)
        for password in passwords
        for rule, minimum in required.items()
        if CHECKS[rule](password) < minimum
    ]
    assert not failing, f"{len(failing)} of {DRAWS} draws break it: {failing[:3]}"
