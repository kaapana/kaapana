"""Checks that volumes of multi-installable apps get their own StorageClass, and that
released-volume-archiver touches only Released PVs of that class whose directory
sits directly in the data dir, moving before deleting and expiring archives by
folder date."""

import datetime
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

KAAPANA = Path(__file__).resolve().parents[1]
LIBRARY_CHART = KAAPANA / "services/utils/kaapana-library-chart"
JUPYTERLAB_CHART = KAAPANA / "services/applications/jupyterlab/jupyterlab-chart"
STORAGE_CHART = KAAPANA / "utils/kaapana-storage-chart"
ARCHIVER = KAAPANA / "services/utils/released-volume-archiver"
ARCHIVER_CHART = ARCHIVER / "released-volume-archiver-chart"
SCRIPT = ARCHIVER / "docker/archive-released-volumes.sh"

APP_CLASS = "kaapana-hostpath-app-data"
FAST_CLASS = "kaapana-hostpath-fast-data-dir"

needs_helm = pytest.mark.skipif(
    shutil.which("helm") is None, reason="helm is not installed"
)


def helm_template(chart, *sets):
    args = ["helm", "template", "rel", str(chart)]
    for value in sets:
        args += ["--set", value]
    rendered = subprocess.run(args, check=True, capture_output=True, text=True).stdout
    return [doc for doc in yaml.safe_load_all(rendered) if doc]


def app_claim_class(tmp_path, multi_installable, *sets):
    # `lookup` returns nothing under `helm template`, so this covers new claims only.
    chart = tmp_path / "jupyterlab-chart"
    shutil.copytree(JUPYTERLAB_CHART, chart)
    shutil.copytree(LIBRARY_CHART, chart / "charts/kaapana-library-chart")
    if not multi_installable:
        meta = yaml.safe_load((chart / "Chart.yaml").read_text())
        meta["keywords"].remove("kaapanamultiinstallable")
        (chart / "Chart.yaml").write_text(yaml.safe_dump(meta))
    docs = helm_template(
        chart,
        "global.services_namespace=services",
        f"global.storage_class_fast={FAST_CLASS}",
        *sets,
    )
    (claim,) = [doc for doc in docs if doc["kind"] == "PersistentVolumeClaim"]
    return claim["spec"]["storageClassName"]


@needs_helm
def test_multi_installable_app_volume_uses_app_class(tmp_path):
    claim_class = app_claim_class(
        tmp_path, True, f"global.storage_class_app={APP_CLASS}"
    )
    assert claim_class == APP_CLASS


@needs_helm
def test_app_volume_falls_back_to_fast_class_without_app_class(tmp_path):
    assert app_claim_class(tmp_path, True) == FAST_CLASS


@needs_helm
def test_single_install_chart_keeps_fast_class(tmp_path):
    assert (
        app_claim_class(tmp_path, False, f"global.storage_class_app={APP_CLASS}")
        == FAST_CLASS
    )


@needs_helm
def test_archiver_chart_renders_daily_job_on_fast_data_dir():
    docs = helm_template(
        ARCHIVER_CHART,
        "global.services_namespace=services",
        "global.fast_data_dir=/data/fast",
        "global.registry_url=registry.example",
        "global.kaapana_build_version=1.0.0",
    )
    by_kind = {doc["kind"]: doc for doc in docs}

    (rule,) = by_kind["ClusterRole"]["rules"]
    assert rule == {
        "apiGroups": [""],
        "resources": ["persistentvolumes"],
        "verbs": ["get", "list", "delete"],
    }

    cronjob = by_kind["CronJob"]
    assert cronjob["spec"]["concurrencyPolicy"] == "Forbid"
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    service_account = by_kind["ServiceAccount"]["metadata"]["name"]
    assert pod["serviceAccountName"] == service_account
    (container,) = pod["containers"]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env == {
        "DATA_DIR": "/data/fast",
        "STORAGE_CLASS": APP_CLASS,
        "RETENTION_DAYS": "30",
    }
    (volume,) = pod["volumes"]
    (mount,) = container["volumeMounts"]
    assert volume["hostPath"]["path"] == mount["mountPath"] == "/data/fast"

    # The class the job selects is the one the storage chart puts in the fast dir.
    storage_classes = {
        doc["metadata"]["name"]: doc
        for doc in helm_template(STORAGE_CHART, "global.fast_data_dir=/data/fast")
    }
    assert storage_classes[APP_CLASS]["parameters"]["pvDir"] == "/data/fast"


def pv(name, phase, storage_class, path):
    return {
        "metadata": {"name": name},
        "spec": {"storageClassName": storage_class, "hostPath": {"path": str(path)}},
        "status": {"phase": phase},
    }


def run_archiver(tmp_path, data_dir, pvs):
    """Runs the script against a stub kubectl; returns (result, deleted PV names)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fixture = tmp_path / "pvs.json"
    fixture.write_text(json.dumps({"items": pvs}))
    deletes = tmp_path / "deletes.log"
    deletes.touch()
    kubectl = bin_dir / "kubectl"
    # A delete that waits fails like on a real cluster: the role has no watch verb.
    kubectl.write_text(
        "#!/usr/bin/env bash\n"
        f'[[ "$1 $2" == "get pv" ]] && exec cat "{fixture}"\n'
        '[[ "$1 $2" == "delete pv" && " $* " == *" --wait=false "* ]] && '
        f'{{ echo "$3" >> "{deletes}"; exit 0; }}\n'
        "exit 1\n"
    )
    kubectl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DATA_DIR": str(data_dir),
        "STORAGE_CLASS": APP_CLASS,
        "RETENTION_DAYS": "30",
    }
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True
    )
    return result, deletes.read_text().split()


needs_jq = pytest.mark.skipif(
    shutil.which("jq") is None, reason="jq is not installed"
)


@needs_jq
def test_archiver_moves_only_released_app_volumes_and_expires_old_archives(tmp_path):
    data = tmp_path / "fast"
    outside = tmp_path / "other"
    today = datetime.date.today()
    archive = data / "archived-volumes"
    old = archive / (today - datetime.timedelta(days=40)).isoformat()
    recent = archive / (today - datetime.timedelta(days=5)).isoformat()
    released = data / "apps-jupyterlab-abc-pv-claim-pvc-1"
    kept = [
        data / "apps-jupyterlab-def-pv-claim-pvc-2",
        data / "services-minio-pv-claim-pvc-3",
        outside / "apps-x-pv-claim-pvc-4",
        data / "nested" / "apps-y-pv-claim-pvc-6",
        old.parent / "notes",
        recent / "apps-z-pv-claim-pvc-7",
    ]
    for directory in [released, old / "apps-w-pv-claim-pvc-8", *kept]:
        directory.mkdir(parents=True)
        (directory / "file").write_text("data")

    result, deleted = run_archiver(
        tmp_path,
        data,
        [
            pv("released", "Released", APP_CLASS, released),
            pv("bound", "Bound", APP_CLASS, kept[0]),
            pv("other-class", "Released", FAST_CLASS, kept[1]),
            pv("outside", "Released", APP_CLASS, kept[2]),
            pv("nested", "Released", APP_CLASS, kept[3]),
            pv("gone", "Released", APP_CLASS, data / "apps-v-pv-claim-pvc-5"),
        ],
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(deleted) == ["gone", "released"]
    assert not released.exists()
    assert (archive / today.isoformat() / released.name / "file").read_text() == "data"
    assert all(directory.exists() for directory in kept)
    assert not old.exists()


@needs_jq
def test_archiver_keeps_pv_when_directory_cannot_be_moved(tmp_path):
    data = tmp_path / "fast"
    released = data / "apps-jupyterlab-abc-pv-claim-pvc-1"
    today = datetime.date.today().isoformat()
    clash = data / "archived-volumes" / today / released.name
    released.mkdir(parents=True)
    clash.mkdir(parents=True)

    result, deleted = run_archiver(
        tmp_path, data, [pv("released", "Released", APP_CLASS, released)]
    )

    assert result.returncode != 0
    assert deleted == []
    assert released.exists()
