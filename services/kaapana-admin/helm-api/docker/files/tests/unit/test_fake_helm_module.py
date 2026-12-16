import inspect

import pytest
from app.dependencies import get_helm
from app.helm import Helm, HelmError, HelmFailureReason, HelmReleaseStatus, HelmResult
from app.main import app

from tests.fake_helm_module import METHODS, Call, FakeHelm
from tests.helpers import CHART, CHART_FILES

REJECTED = HelmResult(ok=False, message="helm rejects the chart.", reason=HelmFailureReason.UNKNOWN)


def _public_methods(cls) -> set[str]:
    return {name for name, member in vars(cls).items() if callable(member) and not name.startswith("_")}


def test_the_fake_has_the_methods_of_the_helm_module():
    assert _public_methods(FakeHelm) == _public_methods(Helm) == set(METHODS)


@pytest.mark.parametrize("method", METHODS)
def test_the_fake_has_the_signatures_of_the_helm_module(method):
    fake, real = getattr(FakeHelm, method), getattr(Helm, method)

    assert inspect.signature(fake) == inspect.signature(real)
    assert inspect.iscoroutinefunction(fake) == inspect.iscoroutinefunction(real)


def test_the_routes_receive_the_fake(helm):
    assert app.dependency_overrides[get_helm]() is helm


@pytest.mark.asyncio
async def test_an_installed_release_has_a_status_until_it_is_uninstalled(helm):
    assert await helm.status("demo", "project-1") is None

    await helm.install("demo", CHART, "project-1")
    await helm.upgrade("demo", CHART, "project-1")
    state = await helm.status("demo", "project-1")

    assert (state.status, state.revision) == (HelmReleaseStatus.DEPLOYED, 2)
    assert await helm.status("demo", "project-2") is None

    await helm.uninstall("demo", "project-1")

    assert await helm.status("demo", "project-1") is None


@pytest.mark.asyncio
async def test_a_dry_run_installs_nothing(helm):
    result = await helm.dry_run("demo", CHART, "project-1")

    assert result.ok
    assert await helm.status("demo", "project-1") is None


@pytest.mark.asyncio
async def test_an_install_returns_the_manifest_that_the_status_shows(helm):
    result = await helm.install("demo", CHART, "project-1")

    assert "name: demo" in result.manifest
    assert (await helm.status("demo", "project-1")).manifest == result.manifest


@pytest.mark.asyncio
async def test_an_install_under_a_release_name_that_is_in_use_is_refused(helm):
    await helm.install("demo", CHART, "project-1")

    result = await helm.install("demo", CHART, "project-1")

    assert not result.ok
    assert "cannot reuse a name" in result.message
    assert (await helm.status("demo", "project-1")).revision == 1
    assert (await helm.install("demo", CHART, "project-2")).ok


@pytest.mark.asyncio
async def test_an_upgrade_of_a_release_that_does_not_exist_is_refused(helm):
    result = await helm.upgrade("demo", CHART, "project-1")

    assert not result.ok
    assert "has no deployed releases" in result.message
    assert await helm.status("demo", "project-1") is None


@pytest.mark.asyncio
async def test_a_call_is_recorded_with_the_values_of_its_file(helm, tmp_path):
    values_file = tmp_path / "values.yaml"
    values_file.write_text("resources:\n  memory: 16\n")

    await helm.install("demo", CHART, "project-1", values_file=values_file, timeout_s=5)
    values_file.unlink()
    await helm.lint(CHART)

    assert helm.calls == [
        Call("install", "demo", CHART, "project-1", {"resources": {"memory": 16}}, 5, CHART_FILES),
        Call("lint", None, CHART, None, None, None, CHART_FILES),
    ]


@pytest.mark.asyncio
async def test_the_files_of_a_chart_folder_are_recorded_during_the_call(helm, tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").touch()

    await helm.lint(chart)
    (chart / "Chart.yaml").unlink()
    await helm.uninstall("demo", "project-1")

    assert [call.chart_files for call in helm.calls] == [["Chart.yaml", "templates"], None]


@pytest.mark.asyncio
async def test_a_chart_archive_has_no_recorded_files(helm, tmp_path):
    archive = tmp_path / "chart-1.0.0.tgz"
    archive.touch()

    await helm.lint(archive)

    assert helm.calls[0].chart_files is None


@pytest.mark.asyncio
async def test_a_result_that_the_test_sets_is_returned_and_installs_nothing(helm):
    helm.results["install"] = REJECTED

    assert await helm.install("demo", CHART, "project-1") == REJECTED
    assert (await helm.dry_run("demo", CHART, "project-1")).ok
    assert await helm.status("demo", "project-1") is None


@pytest.mark.asyncio
async def test_a_result_that_the_test_sets_replaces_the_answer_of_the_fake(helm):
    helm.results["upgrade"] = HelmResult(ok=True, message="")

    assert (await helm.upgrade("demo", CHART, "project-1")).ok
    assert (await helm.status("demo", "project-1")).revision == 1


@pytest.mark.asyncio
async def test_a_result_for_status_fails_the_test(helm):
    helm.results["status"] = REJECTED

    with pytest.raises(AssertionError, match="releases"):
        await helm.status("demo", "project-1")


@pytest.mark.asyncio
async def test_an_error_that_the_test_sets_is_raised(helm):
    helm.errors["status"] = HelmError("helm did not answer.")

    with pytest.raises(HelmError, match="helm did not answer"):
        await helm.status("demo", "project-1")


@pytest.mark.asyncio
async def test_a_result_for_a_method_that_does_not_exist_fails_the_test(helm):
    helm.results["instal"] = REJECTED

    with pytest.raises(AssertionError, match="instal"):
        await helm.install("demo", CHART, "project-1")
