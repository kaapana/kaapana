"""
Guards that the oauth2-proxy chart keeps per-request CSRF cookies on (kaapana#2517).

With one shared CSRF cookie, two login flows started at once overwrite each
other's cookie and the earlier flow's callback ends in 403. oauth2-proxy also
ignores cookie_csrf_per_request_limit while per-request cookies are off.

No cluster, no helm required.

Run from anywhere:
    pytest services/kaapana-admin/oAuth2-proxy/tests/test_oauth2_proxy_csrf.py
"""

import re
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1] / "oAuth2-proxy-chart"


def test_values_enable_csrf_per_request():
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert values["session_storage"]["csrf_per_request"] is True


def test_configmap_sets_csrf_per_request_and_limit():
    template = (CHART / "templates/configmap.yaml").read_text()
    assert re.search(
        r"^\s*cookie_csrf_per_request\s*=\s*"
        r"\{\{\s*\.Values\.session_storage\.csrf_per_request\s*\}\}\s*$",
        template,
        re.MULTILINE,
    )
    assert re.search(
        r"^\s*cookie_csrf_per_request_limit\s*=\s*"
        r"\{\{\s*\.Values\.session_storage\.csrf_per_request_limit\s*\}\}\s*$",
        template,
        re.MULTILINE,
    )
