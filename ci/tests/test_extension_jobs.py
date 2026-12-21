"""Keep the one-job-per-extension and one-job-per-workflow lists complete.

The lists are static, so that a single entry can get its own rule. These tests
fail when an extension or a workflow testcase has no job, or a job has neither.
"""

import re
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import jobs

REPO = Path(__file__).resolve().parents[2]
INSTALLABLE = {"kaapanaworkflow", "kaapanaapplication"}
MAX_NEEDS = 50


def tracked(pattern):
    output = subprocess.check_output(["git", "-C", str(REPO), "ls-files", "--", pattern], text=True)
    return [REPO / line for line in output.splitlines() if (REPO / line).is_file()]


def matrix_entries(job):
    """The matrix as a list of variable sets, one per job GitLab creates."""
    entries = []
    for block in job["parallel"]["matrix"]:
        combinations = [{}]
        for name, values in block.items():
            values = values if isinstance(values, list) else [values]
            combinations = [{**entry, name: value} for entry in combinations for value in values]
        entries += combinations
    return entries


def job_count(job):
    return len(matrix_entries(job)) if isinstance(job.get("parallel"), dict) else 1


@pytest.fixture(scope="module")
def installable_extensions():
    charts = {}
    for path in tracked("*Chart.yaml"):
        chart = yaml.safe_load(path.read_text())
        charts[chart["name"]] = chart
    collection = yaml.safe_load((REPO / "collections/kaapana-collection/requirements.yaml").read_text())
    names = [dependency["name"] for dependency in collection["dependencies"]]
    return {name for name in names if INSTALLABLE & set(charts[name].get("keywords") or [])}


@pytest.fixture(scope="module")
def workflow_files():
    """Testcase file name -> chart that ships it, for files with a testcase that runs."""
    files = {}
    for path in tracked("*/ci-config/*.yaml"):
        cases = [case for case in yaml.safe_load_all(path.read_text()) if case]
        if all(case.get("ci_ignore") for case in cases):
            continue
        assert path.stem not in files, f"two ci-config files are named {path.name}"
        files[path.stem] = yaml.safe_load((path.parents[1] / "Chart.yaml").read_text())["name"]
    return files


def test_every_extension_has_an_install_job(default_config, installable_extensions):
    listed = [entry["EXTENSION"] for entry in matrix_entries(jobs(default_config)["install_extensions"])]
    assert len(listed) == len(set(listed))
    assert set(listed) == installable_extensions


def test_every_workflow_has_a_job(default_config, workflow_files, installable_extensions):
    config = jobs(default_config)
    platform = {entry["WORKFLOW"] for entry in matrix_entries(config["run_workflows"])}
    extension = {entry["WORKFLOW"]: entry["EXTENSION"] for entry in matrix_entries(config["run_extension_workflows"])}
    assert platform == {name for name, chart in workflow_files.items() if chart not in installable_extensions}
    assert extension == {name: chart for name, chart in workflow_files.items() if chart in installable_extensions}


def test_a_testcase_only_depends_on_its_own_file():
    """Each job collects one file, so a ci_after across files could never resolve."""
    for path in tracked("*/ci-config/*.yaml"):
        cases = [case for case in yaml.safe_load_all(path.read_text()) if case]
        steps = {case.get("ci_step") for case in cases}
        assert all(set(case.get("ci_after", ())) <= steps for case in cases), path


def test_every_single_failure_rule_names_a_listed_workflow(default_config):
    job = jobs(default_config)["run_workflows"]
    names = {entry["WORKFLOW"] for entry in matrix_entries(job)}
    tolerated = [rule["if"] for rule in job["rules"] if rule.get("allow_failure")]
    assert "allow_failure" not in job
    for condition in tolerated:
        assert condition.rpartition('$WORKFLOW == "')[2].rstrip('"') in names, condition


def test_needs_stay_below_the_gitlab_limit(default_config):
    config = jobs(default_config)
    for name, job in config.items():
        needed = [need if isinstance(need, dict) else {"job": need} for need in job.get("needs", [])]
        total = sum(1 if "parallel" in need else job_count(config[need["job"]]) for need in needed)
        assert total <= MAX_NEEDS, f"{name} needs {total} jobs"


EXTENSION_JOBS = ["build_extensions", "install_extensions", "run_extension_workflows"]


def extension_sources(config):
    rules = jobs(config)["build_extensions"]["rules"]
    return next(rule["changes"] for rule in rules if "changes" in rule)


def is_covered(path, patterns):
    return any(path == pattern or path.startswith(pattern.removesuffix("**/*")) for pattern in patterns)


@pytest.mark.parametrize("name", EXTENSION_JOBS)
def test_merge_requests_run_extension_jobs_for_the_label_or_a_change(default_config, name):
    rules = [rule for rule in jobs(default_config)[name]["rules"] if "merge_request_event" in rule.get("if", "")]
    label, *_, change, otherwise = rules
    assert "Extension(" in label["if"]
    assert label["when"] == "on_success"
    assert "allow_failure" not in label
    assert change["changes"] == extension_sources(default_config)
    assert otherwise["when"] == "never"
    assert jobs(default_config)[name]["rules"][-2]["when"] == "on_success"


@pytest.mark.parametrize(
    "labels,expected",
    [("Extension", True), ("Bug,Extension,CI", True), ("Extensions", False), ("Extension Stack", False), ("", False)],
)
def test_the_label_is_matched_as_a_whole(default_config, labels, expected):
    rules = jobs(default_config)["build_extensions"]["rules"]
    pattern = next(re.search(r"=~ /(.*)/$", rule["if"])[1] for rule in rules if "Extension(" in rule.get("if", ""))
    assert bool(re.search(pattern, labels)) is expected


def test_a_security_scan_gets_the_extension_images(default_config):
    rules = jobs(default_config)["build_extensions"]["rules"]
    names = [rule.get("if", "") for rule in rules]
    security = next(index for index, condition in enumerate(names) if "Security" in condition)
    assert security < next(index for index, rule in enumerate(rules) if "changes" in rule)


def test_every_extension_source_counts_as_a_change(default_config, installable_extensions):
    """Covers the charts and, through FROM, the local base images of the extensions."""
    patterns = extension_sources(default_config)
    charts = [
        path for path in tracked("*Chart.yaml") if yaml.safe_load(path.read_text())["name"] in installable_extensions
    ]
    missing = [str(path) for path in charts if not is_covered(str(path.relative_to(REPO)), patterns)]

    dockerfiles = {}
    for path in tracked("*Dockerfile"):
        if image := re.search(r'^LABEL IMAGE="?([^"\n]+)"?', path.read_text(), re.MULTILINE):
            dockerfiles[image[1]] = path
    for path in dockerfiles.values():
        if not is_covered(str(path.relative_to(REPO)), patterns):
            continue
        for base in re.findall(r"^FROM (?:--\S+ )?local-only/([^:\s]+)", path.read_text(), re.MULTILINE):
            if not is_covered(str(dockerfiles[base].relative_to(REPO)), patterns):
                missing.append(str(dockerfiles[base]))
    assert not missing


@pytest.mark.parametrize("name", ["install_extensions", "run_extension_workflows"])
@pytest.mark.parametrize(
    "not_built,skipped", [("edk\n", True), ("*\n", True), ("edk-other\n", False), ("", False), (None, False)]
)
def test_an_extension_that_was_not_built_is_not_tested(default_config, tmp_path, name, not_built, skipped):
    job = jobs(default_config)[name]
    assert job["allow_failure"] == {"exit_codes": 77}
    build = next(need for need in job["needs"] if need["job"] == "build_extensions")
    assert build["artifacts"] and build["optional"]
    assert not any("allow_failure" in rule for rule in job["rules"])

    if not_built is not None:
        (tmp_path / "build").mkdir()
        (tmp_path / "build" / "extensions_not_built.txt").write_text(not_built)
    env = {"PATH": "/usr/bin:/bin", "CI_PROJECT_DIR": str(tmp_path), "EXTENSION": "edk"}
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", job["script"][0]], env=env)
    assert result.returncode == (77 if skipped else 0)
    assert any("pytest" in line for line in job["script"][1:])


@pytest.mark.parametrize(
    "name,select",
    [
        ("run_workflows", "--testcase $WORKFLOW"),
        ("run_extension_workflows", "--testcase $WORKFLOW"),
        ("install_extensions", "--extension $EXTENSION"),
    ],
)
def test_a_matrix_job_runs_only_its_own_tests(default_config, name, select):
    assert jobs(default_config)[name]["variables"]["PYTEST_SELECT"] == select


def test_the_tolerated_extension_exists(default_config, installable_extensions):
    arguments = jobs(default_config)["build_extensions"]["variables"]["TOLERATED_EXTENSIONS"].split()
    assert arguments[::2] == ["--tolerate-extension"] * (len(arguments) // 2)
    assert set(arguments[1::2]) <= installable_extensions
