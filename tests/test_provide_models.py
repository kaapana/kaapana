"""Tests for provide_models.py, the model installer of the GetZenodoModel operators."""

import importlib.util
import json
import os
import runpy
import subprocess
import sys
import time
import zipfile
from multiprocessing.pool import ThreadPool
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "services/utils/base-model-installer/docker/files/provide_models.py"
)


@pytest.fixture(autouse=True)
def isolated_imports(monkeypatch):
    monkeypatch.setitem(sys.modules, "tqdm", MagicMock())
    # No notification service outside a workflow pod.
    monkeypatch.setitem(sys.modules, "kaapanapy", None)


@pytest.fixture
def real_requests(monkeypatch):
    # tests/operators puts a mock in place of requests when they are collected.
    for name in [name for name in sys.modules if name.split(".")[0] == "requests"]:
        monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("requests")


def make_archive(path: Path, task_id: str):
    # Like the TotalSegmentator archives: a top-level __MACOSX folder that every
    # archive shares, with an entry directly inside it.
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"__MACOSX/._{task_id}", "")
        archive.writestr(f"{task_id}/dataset.json", "{}")


def test_parallel_extraction_into_one_folder_provides_every_model(
    tmp_path, monkeypatch
):
    spec = importlib.util.spec_from_file_location("provide_models", SCRIPT)
    provide_models = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provide_models)

    task_ids = [f"Dataset{n}" for n in range(4)]
    for task_id in task_ids:
        make_archive(tmp_path / f"{task_id}.zip", task_id)
    target = tmp_path / "models"
    target.mkdir()

    # Widen the gap between zipfile's "folder missing?" check and its creation, so
    # extractions that run at the same time reliably collide on __MACOSX.
    real_makedirs = os.makedirs

    def slow_makedirs(name, *args, **kwargs):
        time.sleep(0.2)
        return real_makedirs(name, *args, **kwargs)

    monkeypatch.setattr(os, "makedirs", slow_makedirs)

    def provide(task_id):
        return provide_models.download_and_extract(
            task_id=task_id,
            model_download_link="unused",
            download_dir=tmp_path,
            extract_model=True,
            extraction_dir=target,
        )

    with ThreadPool(len(task_ids)) as pool:
        results = pool.map(provide, task_ids)

    assert results == [(True, task_id) for task_id in task_ids]
    for task_id in task_ids:
        assert (target / task_id / "dataset.json").is_file()


def test_pods_extracting_into_one_folder_at_once_all_succeed(tmp_path):
    # Two workflow runs started at the same time each run their own model pod.
    task_ids = ["Dataset0", "Dataset1"]
    for task_id in task_ids:
        make_archive(tmp_path / f"{task_id}.zip", task_id)
    target = tmp_path / "models"
    target.mkdir()

    pods = [
        subprocess.Popen(
            [sys.executable, "-c", POD, str(SCRIPT), str(tmp_path), str(target)]
            + task_ids
        )
        for _ in range(2)
    ]

    assert [pod.wait(timeout=60) for pod in pods] == [0, 0]
    for task_id in task_ids:
        assert (target / task_id / "dataset.json").is_file()
        assert (target / task_id / "provided").is_file()


# One model pod: extracts the given archives with the same slowed-down makedirs as
# above, exits 1 if one fails.
POD = """
import importlib.util, os, sys, time
from pathlib import Path
from unittest.mock import MagicMock

sys.modules["tqdm"] = MagicMock()
real_makedirs = os.makedirs
def slow_makedirs(name, *args, **kwargs):
    time.sleep(0.2)
    return real_makedirs(name, *args, **kwargs)
os.makedirs = slow_makedirs

spec = importlib.util.spec_from_file_location("provide_models", sys.argv[1])
provide_models = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provide_models)
archives, target = Path(sys.argv[2]), Path(sys.argv[3])
for task_id in sys.argv[4:]:
    success, _ = provide_models.download_and_extract(
        task_id=task_id,
        model_download_link="unused",
        download_dir=archives,
        extract_model=True,
        extraction_dir=target,
        check_path=target / task_id / "provided",
    )
    if not success:
        sys.exit(1)
"""


def run_script(tmp_path, monkeypatch, *args):
    lookup = tmp_path / "model_lookup.json"
    lookup.write_text(
        json.dumps(
            {
                task_id: {
                    "models": [""],
                    "check_file": "provided",
                    "download_link": f"https://example.org/{task_id}.zip",
                }
                for task_id in ("Good", "Broken", "NotDownloadable")
            }
        )
    )
    archives = tmp_path / "archives"
    archives.mkdir()
    make_archive(archives / "Good.zip", "Good")
    (archives / "Broken.zip").write_bytes(b"not a zip archive")

    real_open = open

    def open_lookup(file, *args, **kwargs):
        if str(file) == "/model_lookup.json":
            file = lookup
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", open_lookup)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--download-dir", str(archives)]
        + ["--extraction-dir", str(tmp_path / "models"), *args],
    )
    runpy.run_path(str(SCRIPT), run_name="__main__")


def test_a_model_that_cannot_be_provided_fails_the_run(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as exit_info:
        run_script(tmp_path, monkeypatch, "--task-ids", "Good,Broken", "-e")

    assert exit_info.value.code == 1
    assert (tmp_path / "models/Good/provided").is_file()
    assert not (tmp_path / "models/Broken/provided").exists()


def test_a_failed_download_fails_the_image_build_and_says_why(
    tmp_path, monkeypatch, caplog, real_requests
):
    def no_connection(*args, **kwargs):
        raise real_requests.exceptions.ConnectionError("proxy refused the connection")

    monkeypatch.setattr(real_requests.Session, "get", no_connection)

    # As the model images' Dockerfiles run it: all models, download only.
    with pytest.raises(SystemExit) as exit_info:
        run_script(tmp_path, monkeypatch, "--all", "true")

    assert exit_info.value.code == 1
    assert "task_id='NotDownloadable'" in caplog.text
    assert "proxy refused the connection" in caplog.text


def test_a_task_id_missing_from_the_lookup_is_skipped(tmp_path, monkeypatch):
    # Logged, not fatal: some TotalSegmentator v2 subtasks ask for ids that its
    # model_lookup.json does not list.
    run_script(tmp_path, monkeypatch, "--task-ids", "Good,NotInLookup", "-e")

    assert (tmp_path / "models/Good/provided").is_file()
