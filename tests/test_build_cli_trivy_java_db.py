"""kaapana-build fetches the Trivy Java DB and the Trivy checks bundle once into the
shared cache; the parallel scan workers use that copy instead of each pulling it from
the mirror."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "build_cli"))

from build_cli.build import TrivyHelper  # noqa: E402


def test_java_db_is_fetched_once_and_workers_skip_it(tmp_path, monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    cache = tmp_path / ".trivy_cache"
    cache.mkdir()
    config = SimpleNamespace(
        trivy_executable="trivy",
        trivy_timeout=60,
        vulnerability_severity_level=["CRITICAL", "HIGH"],
    )
    monkeypatch.setattr(TrivyHelper, "_build_config", config)
    monkeypatch.setattr(TrivyHelper, "_reports_path", tmp_path)
    monkeypatch.setattr(TrivyHelper, "_cache_path", cache)
    container = SimpleNamespace(image_name="app", tag="registry.example.org/app:1.0")

    TrivyHelper._ensure_db()
    TrivyHelper._scan_container_vuln(container, tmp_path)

    *prefetch, scan = commands
    java_db = ["trivy", "image", "--cache-dir", str(cache), "--download-java-db-only"]
    assert java_db in prefetch
    assert "--skip-java-db-update" in scan


def test_checks_bundle_is_fetched_once_before_the_workers(tmp_path, monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    cache = tmp_path / ".trivy_cache"
    cache.mkdir()
    config = SimpleNamespace(
        trivy_executable="trivy",
        trivy_timeout=60,
        parallel_processes=2,
        configuration_check_severity_level=["CRITICAL", "HIGH"],
    )
    state = SimpleNamespace(
        selected_charts=[
            SimpleNamespace(name=name, chartfile=tmp_path / name / "Chart.yaml")
            for name in ("chart-a", "chart-b")
        ],
        selected_containers=[
            SimpleNamespace(
                image_name="app",
                tag="registry.example.org/app:1.0",
                dockerfile=tmp_path / "app" / "Dockerfile",
            )
        ],
    )
    monkeypatch.setattr(TrivyHelper, "_build_config", config)
    monkeypatch.setattr(TrivyHelper, "_build_state", state)
    monkeypatch.setattr(TrivyHelper, "_reports_path", tmp_path)
    monkeypatch.setattr(TrivyHelper, "_cache_path", cache)

    TrivyHelper.misconfiguration_check()

    prefetch, *workers = commands
    assert prefetch[:4] == ["trivy", "config", "--cache-dir", str(cache)]
    assert "--skip-check-update" not in prefetch
    assert len(workers) == 3
    for worker in workers:
        assert worker[:4] == ["trivy", "config", "--cache-dir", str(cache)]
        assert "--skip-check-update" in worker
