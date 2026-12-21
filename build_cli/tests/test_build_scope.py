import pytest
from build_cli.build import BuildConfig, BuildHelper, BuildScope, IssueTracker
from build_cli.container import Status
from build_cli.extension import Extension
from build_cli.helm import HelmChart
from build_cli.helm.helm_chart import KaapanaType
from factories import container, write_extension


def chart(name, kaapana_type=KaapanaType.OTHER, containers=(), dependencies=(), collections=(), preinstalled=()):
    result = HelmChart.__new__(HelmChart)
    result.name = name
    result.version = "0.0.0"
    result.kaapana_type = kaapana_type
    result.chart_containers = set(containers)
    result.chart_dependencies = set(dependencies)
    result.kaapana_collections = set(collections)
    result.preinstall_extensions = list(preinstalled)
    return result


@pytest.fixture
def platform(build_config, build_state, kaapana_dir):
    """A platform with one preinstalled, one helper and two installable charts, and one packaged extension."""
    base = container("base", registry="local-only")
    gpu_base = container("gpu-base", base_images=[base], registry="local-only")
    images = {
        name: container(name, base_images=bases)
        for name, bases in {
            "backend": [base],
            "collection": [],
            "editor": [],
            "helper": [],
            "segmentation": [gpu_base],
            "shared": [base],
            "packaged": [gpu_base],
        }.items()
    }
    editor = chart("editor-chart", KaapanaType.KAAPANA_APPLICATION, [images["editor"]])
    helper = chart("helper-chart", containers=[images["helper"]])
    segmentation = chart(
        "segmentation-workflow", KaapanaType.KAAPANA_WORKFLOW, [images["segmentation"], images["shared"]]
    )
    collection = chart(
        "collection", KaapanaType.EXTENSION_COLLECTION, [images["collection"]], [editor, helper, segmentation]
    )
    backend = chart("backend-chart", containers=[images["backend"], images["shared"]])
    root = chart("platform", KaapanaType.PLATFORM, (), [backend], [collection], [editor])

    extension = Extension.from_manifest(write_extension(kaapana_dir, "packaged"))
    extension.containers = {images["packaged"], images["shared"]}
    build_state.extensions_available.add(extension)
    for item in (root, backend, collection, editor, helper, segmentation):
        build_state.charts_available.add(item)
        build_state.charts_available_by_name[item.name] = item
    build_config.platform_filter = "platform"
    BuildHelper.generate_build_graph(root)
    return extension


def select(build_config, build_state, scope):
    build_config.build_scope = scope
    BuildHelper.select_containers_to_build()
    return {item.image_name for item in build_state.selected_containers}


def test_core_contains_what_a_deployment_needs(platform, build_config, build_state):
    names = select(build_config, build_state, BuildScope.CORE)
    assert names == {"base", "backend", "shared", "collection", "editor", "helper"}
    assert build_state.selected_extensions == set()


def test_extensions_contain_the_rest_with_their_base_images(platform, build_config, build_state):
    names = select(build_config, build_state, BuildScope.EXTENSIONS)
    assert {"segmentation", "packaged", "gpu-base", "base"} <= names
    assert not names & {"backend", "collection", "editor", "helper"}
    assert build_state.selected_extensions == {platform}


def test_both_scopes_together_are_the_full_build(platform, build_config, build_state):
    everything = select(build_config, build_state, BuildScope.ALL)
    core = select(build_config, build_state, BuildScope.CORE)
    extensions = select(build_config, build_state, BuildScope.EXTENSIONS)
    assert core | extensions == everything


def test_the_offline_installer_needs_all_images(build_config):
    build_config.build_scope = BuildScope.CORE
    build_config.create_offline_installation = True
    with pytest.raises(ValueError, match="needs the build scope"):
        BuildConfig.validate_all(build_config)


@pytest.mark.parametrize("broken,expected", [("segmentation", "segmentation-workflow\n"), ("packaged", ""), (None, "")])
def test_extensions_with_a_failed_image_are_reported(platform, build_config, build_state, broken, expected):
    select(build_config, build_state, BuildScope.EXTENSIONS)
    for item in build_state.selected_containers:
        item.status = Status.FAILED if item.image_name == broken else Status.PUSHED
    build_config.build_dir.mkdir()
    BuildHelper.report_extensions_not_built()
    assert (build_config.build_dir / "extensions_not_built.txt").read_text() == expected


def test_report_survives_local_images_retagged_by_the_push(platform, build_config, build_state):
    select(build_config, build_state, BuildScope.EXTENSIONS)
    for item in build_state.selected_containers:
        item.status = Status.FAILED if item.image_name == "segmentation" else Status.PUSHED
        if item.local_image:
            item.tag = f"pushed.example.com/{item.image_name}:1.0.0"
    build_config.build_dir.mkdir()
    BuildHelper.report_extensions_not_built()
    assert (build_config.build_dir / "extensions_not_built.txt").read_text() == "segmentation-workflow\n"


@pytest.mark.parametrize(
    "broken,tolerated,expected",
    [
        (["segmentation"], ["segmentation-workflow"], True),
        (["segmentation"], [], False),
        (["segmentation"], ["other-workflow"], False),
        (["segmentation", "packaged"], ["segmentation-workflow"], False),
        (["packaged"], ["segmentation-workflow"], False),
    ],
)
def test_only_tolerated_failures_are_tolerated(platform, build_config, build_state, broken, tolerated, expected):
    select(build_config, build_state, BuildScope.EXTENSIONS)
    build_config.tolerated_extensions = tolerated
    for item in build_state.selected_containers:
        item.status = Status.FAILED if item.image_name in broken else Status.PUSHED
        if item.status == Status.FAILED:
            IssueTracker.generate_issue(component="Container", name=item.tag, msg="failed", level="ERROR")
    assert BuildHelper.only_tolerated_extensions_failed() is expected
