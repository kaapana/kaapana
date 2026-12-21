import hashlib
import json
from typing import Collection, Set

import networkx as nx
from InquirerPy import inquirer
from treelib.tree import Tree

from build_cli.build import BuildConfig, BuildScope, BuildState, IssueTracker
from build_cli.container import Container, ContainerHelper, Status
from build_cli.extension import Extension, ExtensionHelper
from build_cli.helm import HelmChart, HelmChartHelper
from build_cli.helm.helm_chart import KaapanaType
from build_cli.ui.selector import interactive_select
from build_cli.utils import get_logger

logger = get_logger()


class BuildHelper:
    _build_config: BuildConfig = None  # type: ignore
    _build_state: BuildState = None  # type: ignore

    @classmethod
    def init(cls, build_config: BuildConfig, build_state: BuildState):
        """
        Initialize the ContainerHelper singleton with configuration and build state.

        Args:
            config (BuildConfig): Build configuration object.
            build_state (BuildState): Object managing container build state.
        """
        if cls._build_config is None:
            cls._build_config = build_config
        if cls._build_state is None:
            cls._build_state = build_state

    @classmethod
    def get_platform_version(cls) -> str:
        """
        Get the platform version from the kaapana-admin-chart.

        Returns:
            str | None: Version string if found, else None
        """
        for chart in cls._build_state.charts_available:
            if chart.name == "kaapana-admin-chart":
                return chart.version  # or chart.app_version depending on your HelmChart
        logger.fatal("kaapana-admin-chart not found in charts_available")
        exit(1)

    @classmethod
    def report_unused_containers(cls):
        logger.debug("\nCollect unused containers:\n")
        unused_containers_json_path = cls._build_config.build_dir / "build_containers_unused.json"
        unused_containers = cls._build_state.containers_available - cls._build_state.selected_containers

        with open(unused_containers_json_path, "w") as fp:
            json.dump([c.to_dict() for c in unused_containers], fp, indent=4)

    @classmethod
    def report_image_stats(cls):
        image_stats = ContainerHelper.get_built_images_stats(cls.get_platform_version())

        logger.debug("\nCollect image stats:\n")
        image_stats_json_path = cls._build_config.build_dir / "image_stats.json"

        with open(image_stats_json_path, "w") as fp:
            json.dump(image_stats, fp, indent=4)

    @classmethod
    def report_used_base_images(cls):
        return NotImplemented

    @classmethod
    def report_available_containers(cls):
        logger.debug("\nCollect all containers:\n")
        built_containers_json_path = cls._build_config.build_dir / "containers_available.json"

        with open(built_containers_json_path, "w") as fp:
            json.dump(
                [c.to_dict() for c in cls._build_state.containers_available],
                fp,
                indent=4,
            )

    @classmethod
    def report_available_charts(cls):
        logger.debug("\nCollect all charts:\n")
        built_containers_json_path = cls._build_config.build_dir / "charts_available.json"

        with open(built_containers_json_path, "w") as fp:
            json.dump(
                [c.to_dict() for c in cls._build_state.charts_available],
                fp,
                indent=4,
            )

    @classmethod
    def report_unused_charts(cls):
        return NotImplemented

    @classmethod
    def report_available_extensions(cls):
        logger.debug("\nCollect all extensions:\n")
        extensions_json_path = cls._build_config.build_dir / "extensions_available.json"

        with open(extensions_json_path, "w") as fp:
            json.dump(
                [e.to_dict() for e in sorted(cls._build_state.extensions_available, key=lambda e: e.name)],
                fp,
                indent=4,
            )

    @classmethod
    def generate_report(cls):
        BuildHelper.report_unused_containers()
        BuildHelper.report_used_base_images()
        BuildHelper.report_available_containers()
        BuildHelper.report_available_charts()
        BuildHelper.report_unused_charts()
        BuildHelper.report_available_extensions()
        if cls._build_config.build_scope == BuildScope.EXTENSIONS:
            BuildHelper.report_extensions_not_built()

        if cls._build_config.enable_image_stats:
            BuildHelper.report_image_stats()

    @classmethod
    def generate_build_graph(cls, platform_chart: HelmChart):
        build_graph = cls._build_graph(platform_chart, cls._build_state.extensions_available)
        cls._build_state.build_graph = build_graph

    @classmethod
    def generate_build_tree(cls, platform_chart: HelmChart):
        build_tree_file = cls._build_config.build_dir / platform_chart.name / f"tree-{platform_chart.name}.txt"
        build_tree_file.parent.mkdir(parents=True, exist_ok=True)
        build_tree = cls._build_tree(
            platform_chart, include_containers=True, extensions=cls._build_state.extensions_available
        )

        # Save tree to files
        build_tree.save2file(str(build_tree_file))
        logger.info(f"Build tree saved to: {build_tree_file}")
        for line in build_tree_file.read_text().splitlines():
            logger.info(line.strip())

    @classmethod
    def get_platform_chart(cls) -> HelmChart:
        platform_chart = HelmChartHelper.get_chart(cls._build_config.platform_filter)
        if not platform_chart:
            IssueTracker.generate_issue(
                component=cls.__name__,
                name=f"{cls._build_config.platform_filter}",
                msg=f"Platform chart could not be determined from platform_filter: {cls._build_config.platform_filter}",
                level="FATAL",
            )
            exit(1)

        return platform_chart

    @classmethod
    def select_containers_to_build(cls):
        all_charts = cls._build_state.charts_available
        all_containers = cls._build_state.containers_available
        selected_chart_names = None
        selected_container_names = None

        if cls._build_config.interactive:
            # Step 1: choose Charts or Containers
            choice = inquirer.select(
                message="Do you want to select containers to build directly or by usage in charts?",
                choices=["Charts", "Containers"],
            ).execute()

            # Step 2: perform fuzzy multiselect
            if choice == "Charts":
                selected_chart_names = interactive_select([c.name for c in all_charts], "chart")
            elif choice == "Containers":
                selected_container_names = interactive_select([c.image_name for c in all_containers], "container")

        else:  # Non-interactive
            if cls._build_config.containers_to_build_by_charts:
                selected_chart_names = cls._build_config.containers_to_build_by_charts

            if cls._build_config.containers_to_build:
                selected_container_names = cls._build_config.containers_to_build

        explicit_selection = bool(selected_container_names or selected_chart_names)

        # If any containers are specified, we do not resolve charts.
        if selected_container_names:
            containers = {ContainerHelper.get_container(name) for name in selected_container_names}
            cls._build_state.selected_containers = ContainerHelper.collect_all_local_base_containers(containers)
            ExtensionHelper.select_extensions(cls._build_state.selected_containers, explicit_selection)
            return None

        G = cls._build_state.build_graph
        if selected_chart_names:
            containers_from_charts = set()
            charts = {chart for name in selected_chart_names if (chart := HelmChartHelper.get_chart(name)) is not None}
            for chart in charts:
                containers_from_chart = {n for n in nx.descendants(G, chart) if isinstance(n, Container)}
                containers_from_charts.update(containers_from_chart)
        else:
            charts = cls._build_state.charts_available
            containers_from_charts = {n for n, _ in G.nodes(data=True) if isinstance(n, Container)}
            if cls._build_config.build_scope != BuildScope.ALL:
                containers_from_charts = cls._containers_in_scope(G, cls._build_config.build_scope)
                explicit_selection = cls._build_config.build_scope == BuildScope.CORE
        cls._build_state.selected_charts = charts
        cls._build_state.selected_containers = containers_from_charts
        cls._build_state.images_by_extension = {
            chart.name: [node for node in nx.descendants(G, chart) if isinstance(node, Container)]
            for _, chart in cls._installable_chart_edges(G)
        }
        ExtensionHelper.select_extensions(containers_from_charts, explicit_selection)

    @staticmethod
    def _installable_chart_edges(G: nx.DiGraph) -> list[tuple[HelmChart, HelmChart]]:
        """Return the edges from a collection to its installable charts, without the preinstalled ones."""
        preinstalled = {chart for node in G if isinstance(node, HelmChart) for chart in node.preinstall_extensions}
        return [
            (collection, chart)
            for collection, chart, edge_type in G.edges(data="type")
            if edge_type == "subchart"
            and collection.kaapana_type == KaapanaType.EXTENSION_COLLECTION
            and chart.kaapana_type in {KaapanaType.KAAPANA_WORKFLOW, KaapanaType.KAAPANA_APPLICATION}
            and chart not in preinstalled
        ]

    @classmethod
    def _failed_images_by_extension(cls) -> dict[str, set[Container]]:
        selected = {id(container) for container in cls._build_state.selected_containers}
        images = {
            name: {
                container
                for container in containers
                if id(container) in selected and container.status in {Status.NOT_BUILT, Status.FAILED}
            }
            for name, containers in cls._build_state.images_by_extension.items()
        }
        return {name: containers for name, containers in images.items() if containers}

    @classmethod
    def report_extensions_not_built(cls):
        """Write the installable charts that miss an image, one name per line. Empty if all were built."""
        report = cls._build_config.build_dir / "extensions_not_built.txt"
        report.write_text("".join(f"{name}\n" for name in sorted(cls._failed_images_by_extension())))

    @classmethod
    def only_tolerated_extensions_failed(cls) -> bool:
        """Whether every issue of this build is an image that only tolerated extensions need."""
        if not cls._build_config.tolerated_extensions:
            return False
        failed = cls._failed_images_by_extension()
        if not failed or not set(failed) <= set(cls._build_config.tolerated_extensions):
            return False
        tags = {container.tag for containers in failed.values() for container in containers}
        return all(issue.name in tags for issue in IssueTracker.issues)

    @classmethod
    def _containers_in_scope(cls, G: nx.DiGraph, scope: BuildScope) -> set[Container]:
        """
        Split the containers of a full build into the platform and its installable extensions.

        A container that both need belongs to the core. Preinstalled extensions and the helper
        charts of a collection are part of the core, because a deployment does not work without them.
        """
        platform_chart = cls.get_platform_chart()
        extensions = [node for node in G if isinstance(node, Extension)]

        core_graph = G.copy()
        core_graph.remove_nodes_from(extensions)
        core_graph.remove_edges_from(cls._installable_chart_edges(G))

        core = {node for node in nx.descendants(core_graph, platform_chart) if isinstance(node, Container)}
        core = ContainerHelper.collect_all_local_base_containers(core)
        if scope == BuildScope.CORE:
            return core

        containers = {node for node in G if isinstance(node, Container)} - core
        for extension in extensions:
            if not extension.containers <= core:
                containers |= extension.containers
        return ContainerHelper.collect_all_local_base_containers(containers)

    @classmethod
    def collect_chart_containers(cls, chart: HelmChart) -> Set[Container]:
        containers: Set[Container] = set()
        visited_charts: Set[HelmChart] = set()

        def _collect(chart: HelmChart):
            if chart in visited_charts:
                return
            visited_charts.add(chart)

            # add chart's own containers
            containers.update(chart.chart_containers)

            # recurse into dependencies
            for dep in chart.chart_dependencies:
                _collect(dep)
            for coll in chart.kaapana_collections:
                _collect(coll)
            for ext in chart.preinstall_extensions:
                _collect(ext)

        _collect(chart)
        base_containers = ContainerHelper.collect_all_local_base_containers(containers)
        containers.update(base_containers)
        return containers

    @staticmethod
    def _build_graph(root_chart: HelmChart, extensions: Collection[Extension] = ()) -> nx.DiGraph:
        G = nx.DiGraph()
        visited = set()  # Track fully processed charts
        expanded: set[Container] = set()

        def add_base_images(container: Container):
            if container in expanded:
                return
            expanded.add(container)
            for base in container.base_images:
                G.add_node(base, type="container")
                G.add_edge(container, base, type="base-image")
                if isinstance(base, Container):
                    add_base_images(base)

        def add_chart(chart: HelmChart):
            if chart in visited:  # Only skip if fully processed
                return
            visited.add(chart)  # Mark as processed

            G.add_node(chart, type="chart")

            # Dependencies
            for dep in chart.chart_dependencies:
                G.add_edge(chart, dep, type="subchart")
                add_chart(dep)

            # Collections
            for coll in chart.kaapana_collections:
                G.add_edge(chart, coll, type="collection")
                add_chart(coll)

            # Containers
            for container in chart.chart_containers:
                G.add_node(container, type="container")
                G.add_edge(chart, container, type="produces")

                for base in container.base_images:
                    G.add_node(base, type="container")
                    G.add_edge(container, base, type="base-image")

        # Start recursion from root
        add_chart(root_chart)

        # Extensions hang below the platform chart, so that a full build also builds their containers.
        # A container only starts when all its local base images are built, so the whole chain is added.
        for extension in extensions:
            G.add_node(extension, type="extension")
            G.add_edge(root_chart, extension, type="extension")
            for container in extension.containers:
                G.add_node(container, type="container")
                G.add_edge(extension, container, type="produces")
                add_base_images(container)

        return G

    @staticmethod
    def _build_tree(root_chart: HelmChart, include_containers=False, extensions: Collection[Extension] = ()):
        """
        Generate a Tree() from a list of root charts.
        Optionally include containers and their base images.
        Guarantees unique node IDs using a hash of the full hierarchical path.
        Only include allowed root charts and skip runtime-only charts.
        """
        build_tree = Tree()
        build_tree.create_node("ROOT", "ROOT")

        def add_chart(chart: HelmChart, parent_tree_id: str, path_prefix=""):
            # Skip runtime-only charts
            if getattr(chart, "runtime_only", False):
                return

            # Full path for hashing
            current_path = f"{path_prefix}/{chart.name}"
            tree_id = BuildHelper.hash_id(current_path)
            build_tree.create_node(chart.name, tree_id, parent=parent_tree_id)

            # Add containers if requested
            if include_containers and getattr(chart, "chart_containers", None):
                containers_path = f"{current_path}/containers"
                containers_id = BuildHelper.hash_id(containers_path)
                build_tree.create_node("containers", containers_id, parent=tree_id)

                for container in chart.chart_containers:
                    container_path = f"{containers_path}/{container.image_name}:{container.version}"
                    c_id = BuildHelper.hash_id(container_path)
                    build_tree.create_node(container.tag, c_id, parent=containers_id)

                    # Base images
                    if getattr(container, "base_images", None):
                        base_path = f"{container_path}/base-images"
                        base_id = BuildHelper.hash_id(base_path)
                        build_tree.create_node("base-images", base_id, parent=c_id)
                        for base in container.base_images:
                            base_img_path = f"{base_path}/{base.image_name}:{base.version}"
                            base_img_id = BuildHelper.hash_id(base_img_path)
                            build_tree.create_node(
                                f"{base.image_name}:{base.version}",
                                base_img_id,
                                parent=base_id,
                            )

            # Recurse into sub-charts / dependencies
            if getattr(chart, "chart_dependencies", None):
                subcharts_path = f"{current_path}/sub-charts"
                subcharts_id = BuildHelper.hash_id(subcharts_path)
                build_tree.create_node("sub-charts", subcharts_id, parent=tree_id)
                for dep in chart.chart_dependencies:
                    add_chart(dep, subcharts_id, path_prefix=current_path)

        add_chart(root_chart, "ROOT")

        if extensions:
            root_path = f"/{root_chart.name}"
            extensions_path = f"{root_path}/extensions"
            extensions_id = BuildHelper.hash_id(extensions_path)
            build_tree.create_node("extensions", extensions_id, parent=BuildHelper.hash_id(root_path))
            for extension in sorted(extensions, key=lambda e: (e.name, e.version)):
                extension_path = f"{extensions_path}/{extension.id}"
                extension_id = BuildHelper.hash_id(extension_path)
                build_tree.create_node(f"{extension.name}:{extension.version}", extension_id, parent=extensions_id)
                if include_containers:
                    for container in sorted(extension.containers):
                        container_id = BuildHelper.hash_id(f"{extension_path}/{container.tag}")
                        build_tree.create_node(container.tag, container_id, parent=extension_id)

        return build_tree

    @staticmethod
    def hash_id(path: str) -> str:
        """Generate a short SHA1 hash from a string."""
        return hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
