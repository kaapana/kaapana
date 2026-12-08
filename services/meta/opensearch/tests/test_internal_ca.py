"""OpenSearch's own TLS chain must not depend on the platform certificate being a CA.

Runs generate-certificates.sh as OpenSearch's init container does, with a platform
certificate from an external CA (CA:FALSE), and checks the node certificate against the
CA file OpenSearch is configured to trust. Needs openssl and keytool; no cluster.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

OPENSEARCH = Path(__file__).resolve().parents[1]
SCRIPT = OPENSEARCH / "docker/init-certificates/files/generate-certificates.sh"
CONFIGMAP = OPENSEARCH / "opensearch-chart/templates/configmap.yaml"


def _self_signed(folder: Path, name: str, is_ca: str) -> None:
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", f"/CN={name}", "-keyout", folder / f"{name}-key.pem",
         "-out", folder / f"{name}.pem",
         "-addext", f"basicConstraints=critical,CA:{is_ca}"],
        check=True, capture_output=True,
    )


@pytest.mark.skipif(
    not (shutil.which("openssl") and shutil.which("keytool")),
    reason="needs openssl and keytool",
)
def test_node_certificate_verifies_with_platform_certificate_from_external_ca(tmp_path):
    # the platform certificate, under the name the init container mounts it as
    _self_signed(tmp_path, "root-ca", "FALSE")
    _self_signed(tmp_path, "internal-ca", "TRUE")
    subprocess.run(["bash", SCRIPT], cwd=tmp_path, check=True, capture_output=True)

    config = CONFIGMAP.read_text()
    trusted = re.search(r"ssl\.http\.pemtrustedcas_filepath:\s*(\S+)", config)[1]
    result = subprocess.run(
        ["openssl", "verify", "-purpose", "sslserver", "-CAfile", tmp_path / trusted,
         tmp_path / "node1.pem"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
