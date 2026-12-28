"""
kaapanactl's migrate() turns on the keycloak chart's migration init container
(global.keycloak_migration_bootstrap) whenever the platform version changes. Then
a kaapana-admin client without the kc-admin-api scope is repaired without the old
admin password, also after a patch release or a newer build.

The function is cut out of kaapanactl.sh and runs in bash with stubs. No cluster
is needed.

Run from anywhere:
    pytest services/kaapana-admin/keycloak/keycloak-setup/tests/test_kaapanactl_keycloak_bootstrap.py
"""

import os
import re
import subprocess
from pathlib import Path

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "platforms").is_dir() and (parent / "services").is_dir():
            return parent
    raise RuntimeError("repo root not found")


MIGRATE = re.search(
    r"^function migrate\(\) \{\n.*?^\}\n",
    (_repo_root() / "kaapanactl.sh").read_text(encoding="utf-8"),
    flags=re.M | re.S,
).group(0)

HARNESS = """
GREEN= YELLOW= RED= NC=
run_migration_chart() { echo "migration chart: $1 -> $2"; }
prompt_user_backup() { return 0; }
KEYCLOAK_MIGRATION_BOOTSTRAP=false
migrate
echo "KEYCLOAK_MIGRATION_BOOTSTRAP=$KEYCLOAK_MIGRATION_BOOTSTRAP"
"""


def run_migrate(tmp_path: Path, installed, target: str, migration_enabled: bool = True) -> list[str]:
    """Run migrate() for an installation of version `installed` (None: fresh install)."""
    data_dir = tmp_path / "fast_data"
    data_dir.mkdir()
    if installed is not None:
        (data_dir / "version").write_text(installed + "\n")
    env = dict(
        os.environ,
        FAST_DATA_DIR=str(data_dir),
        PLATFORM_VERSION=target,
        MIGRATION_ENABLED=str(migration_enabled).lower(),
        QUIET="true",
    )
    result = subprocess.run(["bash", "-c", MIGRATE + HARNESS], env=env, capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


@pytest.mark.parametrize(
    "installed, target",
    [
        ("0.7.1", "0.7.2"),
        ("0.7.0-431-gbd6962decd", "0.7.0-440-g0123456789"),
    ],
    ids=["patch release", "newer develop build"],
)
def test_new_version_within_the_minor_prepares_the_keycloak_repair(tmp_path, installed, target):
    out = run_migrate(tmp_path, installed, target)

    assert out[-1] == "KEYCLOAK_MIGRATION_BOOTSTRAP=true"
    assert not any(line.startswith("migration chart") for line in out)


def test_patch_release_prepares_the_keycloak_repair_without_migrations(tmp_path):
    # --no-migration skips the migration chart; the Keycloak repair does not need it.
    out = run_migrate(tmp_path, "0.7.1", "0.7.2", migration_enabled=False)

    assert out[-1] == "KEYCLOAK_MIGRATION_BOOTSTRAP=true"


def test_redeploy_of_the_same_version_leaves_keycloak_alone(tmp_path):
    out = run_migrate(tmp_path, "0.7.0-431-gbd6962decd", "0.7.0-431-gbd6962decd")

    assert out[-1] == "KEYCLOAK_MIGRATION_BOOTSTRAP=false"


def test_fresh_install_leaves_keycloak_alone(tmp_path):
    out = run_migrate(tmp_path, None, "0.8.0")

    assert out[-1] == "KEYCLOAK_MIGRATION_BOOTSTRAP=false"


def test_new_minor_version_runs_the_migration_chart(tmp_path):
    # run_migration_chart turns the Keycloak repair on once the migration job succeeded.
    out = run_migrate(tmp_path, "0.7.1", "0.8.0")

    assert "migration chart: 0.7.1 -> 0.8.0" in out
