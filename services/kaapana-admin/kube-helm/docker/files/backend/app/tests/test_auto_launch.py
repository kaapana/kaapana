# Runs app/auto_launch.py with its helm, AII and settings boundary stubbed out, so
# the per-project reconcile can be checked offline.
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "auto_launch.py"
PROJECTS = [
    {"id": s, "name": n, "short_id": s, "kubernetes_namespace": f"ns-{s}"}
    for n, s in [("admin", "admin"), ("p1", "aaaa1111"), ("p2", "bbbb2222")]
]
# Helm status by release: every project namespace is there, and p1 has "sync".
RELEASES = {
    **{p["kubernetes_namespace"]: "deployed" for p in PROJECTS},
    "sync-aaaa1111": "deployed",
}
SYNC = '[{"name": "sync", "version": "1"}]'


def uninstall(release_name, helm_namespace, status):
    """utils.run_supervised_uninstall where it succeeds."""
    assert (helm_namespace, status) == ("admin", "failed")
    del RELEASES[release_name]
    return True, ""


def reconcile(apps, exclude_projects='["admin"]'):
    """One reconcile pass over PROJECTS, where p1 already has the release
    sync-aaaa1111; returns the install payloads."""
    installed = []
    app = ModuleType("app")
    app.helm_helper = SimpleNamespace(
        CHART_STATUS_DEPLOYED="deployed",
        CHART_STATUS_FAILED="failed",
        helm_show_chart=lambda **k: {},
    )
    app.utils = SimpleNamespace(
        get_helm_status_name=lambda *a: "deployed",
        run_supervised_uninstall=uninstall,
        collect_helm_deployments=lambda: {
            "chart-1": [{"name": n, "status": s} for n, s in RELEASES.items()]
        },
        helm_install=lambda payload, **k: installed.append(payload),
    )
    settings = SimpleNamespace(
        release_name="platform",
        helm_namespace="admin",
        aii_service_url="http://aii",
        auto_launch_project_apps=apps,
        auto_launch_exclude_projects=exclude_projects,
    )
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: PROJECTS)
    stubs = {
        "app": app,
        "app.config": SimpleNamespace(settings=settings),
        "app.repeat_timer": SimpleNamespace(RepeatedTimer=None),
        "httpx": SimpleNamespace(get=lambda *a, **k: response),
        "kaapanapy": SimpleNamespace(),
        "kaapanapy.logger": SimpleNamespace(get_logger=lambda _: mock.Mock()),
    }
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("app.auto_launch", MODULE)
        auto_launch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(auto_launch)
        auto_launch.reconcile_project_apps()
    return installed


def test_reconcile_installs_app_only_for_projects_without_one():
    # p1 already has its release and admin is excluded, so only p2 gets an
    # install, carrying its own project context (#2264).
    installed = reconcile('[{"name": "sync", "version": "1"}]')
    assert [p["release_name"] for p in installed] == ["sync-bbbb2222"]
    assert installed[0]["extension_params"]["project_namespace"] == "ns-bbbb2222"


def test_an_app_waits_for_the_namespace_of_its_project(monkeypatch):
    # The AII lists a new project before its namespace exists (#2264).
    monkeypatch.setitem(RELEASES, "ns-bbbb2222", "pending-install")
    assert reconcile(SYNC) == []
    monkeypatch.delitem(RELEASES, "ns-bbbb2222")
    assert reconcile(SYNC) == []


def test_a_failed_app_is_removed_and_installed_again(monkeypatch):
    monkeypatch.setitem(RELEASES, "sync-bbbb2222", "failed")
    assert [p["release_name"] for p in reconcile(SYNC)] == ["sync-bbbb2222"]
    assert "sync-bbbb2222" not in RELEASES


def test_a_failed_app_that_cannot_be_removed_does_not_stop_the_others(monkeypatch):
    # p1's app stays failed; p2 comes after it and still gets its own.
    monkeypatch.setitem(RELEASES, "sync-aaaa1111", "failed")
    for uninstall in (
        mock.Mock(return_value=(False, "uninstalling")),
        mock.Mock(side_effect=TimeoutError),
    ):
        monkeypatch.setitem(globals(), "uninstall", uninstall)
        assert [p["release_name"] for p in reconcile(SYNC)] == ["sync-bbbb2222"]
        uninstall.assert_called_once()


def test_an_app_that_is_still_changing_is_left_alone(monkeypatch):
    for status in ("pending-install", "uninstalling"):
        monkeypatch.setitem(RELEASES, "sync-bbbb2222", status)
        assert reconcile(SYNC) == []


def test_an_apps_own_exclude_list_replaces_the_default():
    # "login" names no project to skip, so it reaches admin as well; "sync" keeps
    # the default list. The key is the reconciler's, not a chart parameter.
    installed = reconcile(
        '[{"name": "sync", "version": "1"},'
        ' {"name": "login", "version": "1", "exclude_projects": []}]'
    )
    assert [p["release_name"] for p in installed] == [
        "sync-bbbb2222",
        "login-admin",
        "login-aaaa1111",
        "login-bbbb2222",
    ]
    assert all("exclude_projects" not in p["extension_params"] for p in installed)
