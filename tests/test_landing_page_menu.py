"""Pins the main-menu layout to the entries it references and to the OPA policy.

The landing page renders its sidebar from the ``defaultMenu.json`` key of the
``landing-page-config`` ConfigMap. Two things about that arrangement fail quietly
rather than loudly, and each is one class below:

* a mistyped ``{section, subSection}`` resolves to nothing, so the entry is simply not
  drawn - the same way an entry disappears when its application is not installed, which
  is a wanted behaviour and therefore hides the mistake;
* an entry that must stay admin-only becomes reachable for role ``user``, and then shows
  up in everybody's sidebar, because the menu hides such entries only by asking the OPA
  policy.

The second is the reason this file exists. Patient Erasure, Deploy Configuration,
Platform Update and DAG Studio are admin tools whose applications deliberately do *not*
allowlist themselves for role ``user``; the menu keeps them out of a normal user's
sidebar purely because ``allowed_user_endpoints`` denies their paths.

Reads the chart templates as text; needs no cluster, no helm and no YAML parser.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIGMAP = (
    REPO_ROOT
    / "services/base/landing-page-kaapana/landing-page-kaapana-chart/templates/configmap.yaml"
)
DATA_REGO = (
    REPO_ROOT / "services/kaapana-admin/auth-backend/auth-backend-chart/files/data.rego"
)

# Sections and subSections that no chart ships: an application patches them into the
# ConfigMap at runtime. subSection key -> the path it opens, because the two differ
# ("patienterasure" opens "/patient-erasure/") and the policy check needs the path.
# This table is the only place the chart's menu meets those applications, so a rename
# in one of their patchers has to be mirrored here.
RUNTIME_PATCHED = {
    "workflowtasklist": {"tasklist": "/workflow-tasklist/"},
    "niftiviewer": {"viewer": "/nifti-viewer/"},
    "racoonmonitoring": {
        "overview": "/racoon-monitoring/superset/dashboard/racoon-monitoring/",
        "studies": "/racoon-monitoring/superset/dashboard/racoon-monitoring-studies/",
        "infrastructure": (
            "/racoon-monitoring/superset/dashboard/racoon-monitoring-infrastructure/"
        ),
    },
    "system": {
        "patienterasure": "/patient-erasure/",
        "deployconfig": "/deploy-config/",
        "platformupdate": "/platform-update/",
        "dagstudio": "/dag-studio/",
    },
    # Built client-side from /kaapana-backend/get-os-dashboards, keyed by a slug of the
    # dashboard title. Meta-Dashboard is the one the platform ships.
    "meta": {"meta-dashboard": "/meta/app/dashboards"},
}

# Entries that must never be reachable without the admin role. The first four are the
# admin applications above; the rest are raw infrastructure UIs.
ADMIN_ONLY_LABELS = {
    "Patient Erasure",
    "Deploy Configuration",
    "Platform Update",
    "DAG Studio",
    "Airflow",
    "Kubernetes",
    "Keycloak",
    "Traefik",
    "Prometheus",
    "Grafana",
    "PACS",
}

ITEM_TYPES = {"link", "webpage", "group", "externalSection", "externalSections"}


def _block_after(marker: str, text: str) -> str:
    """The indented body following a ``key: |-`` marker, dedented by four spaces."""
    body = text[text.index("\n", text.index(marker)) + 1 :]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith(" ") and not line.startswith("{{"):
            break
        lines.append(line[4:] if line.startswith("    ") else line)
    return "\n".join(lines)


def load_menu() -> dict:
    """The chart's default layout: the else-branch of the landing_page_menu_b64 switch."""
    text = CONFIGMAP.read_text(encoding="utf-8")
    block = _block_after("defaultMenu.json: |-", text)
    start = block.index("{{- else }}") + len("{{- else }}")
    return json.loads(block[start : block.index("{{- end }}", start)])


def chart_sections() -> dict[str, dict[str, str]]:
    """{section: {subSection: linkTo}} as shipped in defaultExternalWebpages.json."""
    raw = _block_after("defaultExternalWebpages.json: |-", CONFIGMAP.read_text(encoding="utf-8"))
    # Helm expressions only ever appear inside values here, so dropping them keeps the
    # block parseable as JSON.
    parsed = json.loads(re.sub(r"\{\{[^}]*\}\}", "", raw))
    return {
        key: {
            sub: (spec or {}).get("linkTo", "")
            for sub, spec in (val.get("subSections") or {}).items()
        }
        for key, val in parsed.items()
    }


def resolved_sections() -> dict[str, dict[str, str]]:
    known = chart_sections()
    for section, subs in RUNTIME_PATCHED.items():
        known.setdefault(section, {}).update(subs)
    return known


def iter_entries():
    """Every rendered entry as (label, item), flattening groups one level."""
    for item in load_menu().get("items", []):
        if item.get("type") == "group":
            for child in item.get("items", []):
                yield child.get("label"), child
        else:
            yield item.get("label"), item


class TestLayoutShape:
    def test_every_item_has_a_known_type(self):
        for item in load_menu()["items"]:
            assert item.get("type") in ITEM_TYPES, item

    def test_every_entry_has_a_label_and_a_target(self):
        for label, item in iter_entries():
            if item.get("type") == "externalSections":
                continue
            assert label, f"entry without a label: {item}"
            has_route = bool(item.get("to"))
            has_page = bool(item.get("section") and item.get("subSection"))
            assert has_route or has_page, f"{label} points nowhere: {item}"

    def test_a_catch_all_keeps_newly_injected_sections_reachable(self):
        types = [item.get("type") for item in load_menu()["items"]]
        assert "externalSections" in types, (
            "without the catch-all, a section a future application patches into the "
            "ConfigMap would never appear in the menu"
        )


class TestReferencesResolve:
    def test_the_configmap_parses_at_all(self):
        """Without this, a parsing slip makes the check below vacuously pass."""
        sections = chart_sections()
        assert {"store", "meta", "system"} <= set(sections), sections.keys()
        assert "airflow" in sections["system"], sections["system"].keys()

    def test_every_reference_names_something_that_exists(self):
        known = resolved_sections()
        for label, item in iter_entries():
            section, sub = item.get("section"), item.get("subSection")
            if not section or not sub:
                continue
            assert section in known, f"{label}: unknown section {section!r}"
            assert sub in known[section], (
                f"{label}: {section!r} has no subSection {sub!r} - the entry would be "
                "silently dropped at render time"
            )


class TestAdminOnlyEntries:
    @staticmethod
    def user_endpoint_patterns() -> list[str]:
        text = DATA_REGO.read_text(encoding="utf-8")
        start = text.index("allowed_user_endpoints := [")
        # The list closes on a "]" in the first column. Searching for any "]" would stop
        # inside the first entry's "methods" array and silently yield a single pattern.
        return re.findall(r'"path":\s*"([^"]+)"', text[start : text.index("\n]", start)])

    def test_the_policy_parses_at_all(self):
        patterns = self.user_endpoint_patterns()
        assert len(patterns) > 10, (
            f"only parsed {len(patterns)} allowed_user_endpoints patterns; the list is "
            "much longer, so parsing broke"
        )
        assert any(p.startswith("^/datasets") for p in patterns), patterns

    def test_admin_only_entries_are_not_reachable_for_role_user(self):
        patterns = self.user_endpoint_patterns()
        known = resolved_sections()
        for label, item in iter_entries():
            if label not in ADMIN_ONLY_LABELS:
                continue
            target = item.get("to") or known.get(item.get("section"), {}).get(
                item.get("subSection")
            )
            assert target, f"{label}: cannot resolve a path to check the policy against"
            hits = [p for p in patterns if re.match(p, target)]
            assert not hits, (
                f"{label} ({target}) is reachable for role 'user' via {hits}; it must "
                "stay admin-only, and the menu hides it only because the policy denies it"
            )

    def test_every_admin_only_label_is_actually_in_the_menu(self):
        """Guards the guard: a renamed entry must not quietly leave the check behind."""
        labels = {label for label, _ in iter_entries()}
        missing = ADMIN_ONLY_LABELS - labels
        assert not missing, f"ADMIN_ONLY_LABELS names entries the menu no longer has: {missing}"

    def test_the_check_only_covers_the_statically_declared_policy(self):
        """An application may allowlist itself for role `user` by patching the deployed
        rego-configmap at runtime, which this file cannot see - racoon-monitoring does
        exactly that. None of ADMIN_ONLY_LABELS may ever gain such a patcher, so the
        check above stays meaningful; this test records the limit rather than proving it."""
        assert "racoon-monitoring" not in DATA_REGO.read_text(encoding="utf-8")
