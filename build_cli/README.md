# Installation

`build_cli` is a pip-installable package. Install it together with the
extension libraries of this repository. `build_cli` uses them to validate the
workflow extensions. An editable install is recommended, because the tool builds
the repository it lives in:

```
pip install -e lib/kaapana_containers -e lib/kaapana_extensions -e build_cli/
```

The libraries are not on PyPI, so pip cannot install them as dependencies of
`build_cli`.

The unit tests need the `test` extra:

```
pip install -e "build_cli/[test]"
pytest build_cli/tests
```

This installs the `kaapana-build` console command.

# Usage

The build is started through the installed command:

```
kaapana-build [OPTIONS]
```

This is the supported entry point. (`python -m build_cli` also exists, but run
it from outside the repository root — the project folder and the package share
the name `build_cli`, so a bare `import build_cli` / `-m build_cli` started from
the repo root resolves the empty outer folder instead of the package.)

Every option can also be supplied via an environment variable (and therefore a
`.env` file in the current working directory, which is loaded automatically).
See `.env_template` in the repository root for all supported variables and their
defaults. For the full list of command-line flags run:

```
kaapana-build --help
```

# Script Structure

The package lives at `build_cli/build_cli/`. `cli.py` is the entry point
(`kaapana-build` → `build_cli.cli:main`).

```text
├── __init__.py
├── __main__.py        (enables `python -m build_cli`)
├── cli.py             (entry point: Typer app + main())
├── build
│   ├── __init__.py
│   ├── build_config.py
│   ├── build_helper.py
│   ├── build_state.py
│   ├── issue_tracker.py
│   ├── offline_installer_helper.py
│   └── security_scanner.py
├── ui
│   ├── __init__.py
│   ├── progress.py
│   └── selector.py
├── configs
│   ├── .trivyignore.yaml
│   ├── fake-values.yaml
│   └── microk8s_images.json
├── container
│   ├── __init__.py
│   ├── container.py
│   ├── container_helper.py
│   ├── coordinator.py
│   └── worker.py
├── extension
│   ├── __init__.py
│   ├── extension.py
│   └── extension_helper.py
├── helm
│   ├── __init__.py
│   ├── helm_chart.py
│   └── helm_chart_helper.py
└── utils
    ├── __init__.py
    ├── command_utils.py
    ├── git_utils.py
    ├── logger.py
    └── path_ignore.py
```

## Build

Pure singleton class -> classes that are never initialized and have only class and static methods

#### build_config.py

- Pure singleton class
- Configuration from build_config.py and CLI is merged and validated in pydantic singleton class that is shared accross the whole build
- Includes only static information

#### build_helper.py

- Pure singleton class
- Select platform-chart
- generate build tree
- generate build graph
- generate deploy script
- generates report
- select containers to build

#### build_state.py

- Pure singleton class
- holds all the information about the build in the singleton class and it is used throughout the whole script
- includes dynamic information -> set of containers objects, set of chart objects that are continuously updated as the build progresses

#### issue_tracker.py

- Pure singleton class
- reporting tool that collects non fatal errors and prints them at the end of the build, or immediately if exit_on_error.

#### offline_installer_helper.py

- Pure singleton class
- Helps with offline installation - downloads snap and helm packages + selected containers

#### security_scanner.py

- Pure singleton class
- Manages security scans via trivy
  - misconfiguration
  - sbom
  - vuln scan
  - offline packages scan

## ui

#### progress.py

- rich dashboard and alive_bar progressbar helper

#### selector.py

- interactive mode

## configs

- additional configuration files

## container

- Mainly concerned about Container logic

#### container.py

- BaseImage - reference to the base image, can be local or online, of local than eventualyl resolved into container
- Container - Container parsed from Dockerfile with resolved base_images, able to build itself and push itself.
- Status - Container status

#### container_helper.py

- Pure singleton class
- Contains build and other container orchestration helper functions -> multithreading build, base-image dependency resolution, progress bar, resolving string references into objects, etc.

#### coordinator.py

- BuildCoordinator - orchestrates the multithreaded container build: holds the ready/waiting queue (QueueItem) and dispatches ready containers to worker threads; `start()` runs the build to completion.

#### worker.py

- BuildWorker - thread worker that builds and pushes a single container (`process_container`) and emits build events back to the coordinator.

## extension

- Workflow extensions in `data-processing/workflows`, each defined by an `extension_manifest.json`

#### extension.py

- Extension - parsed and validated manifest, the images its DAG files use, and the containers of these images
- The manifest must have a UUID `id`, a list of `dependencies` and only `workflow-v1` contents, because the extension manager rejects everything else

#### extension_helper.py

- Pure singleton class
- Collects and validates the extensions, links them to their containers and selects the extensions of a build

## helm

#### helm_chart.py

- HelmChart parsed from chartfile and adjacent .yaml files
- Resolved HelmChart contains its dependencies (HelmChart), collections (HelmChart), and directly used containers (for recursive dependencies traverse through dependencies and collections)
- Containes build, lint, kubeconform validation functionality

#### helm_chart_helper.py

- Pure singleton class
- Orchestrates build, order, linting, pushing ...

## utils

#### command_utils.py

- Pure Singleton class
- Helps with bash commands (Cannot be used everywhere as our Bash Commands differs a lot)

#### git_utils.py

- Pure Singleton class
- get git version, and branch information

#### logger.py

- Universal logger utility -> get_logger() by default return build logger

#### path_ignore.py

- should_ignore_path() - matches a path against build_ignore_patterns (wildcards); used when collecting Dockerfiles, charts and extension manifests.

# Build Architecture

1. Initialize config and necessarry helpers:
   1. Fill BuildConfig
   2. Create empty BuildState, ContainerHelper and ChartHelper

2. Collect containers
   1. Parse kaapana_dir for Dockerfiles (except build_ignore_patterns), create Container and BaseImage objects and store them in the BuildState. (Cannot resolve base images, as at the time of dockerfile processing, base image might not have been discovered yet!)
   2. Resolve base image string references into Containers from available containers in BuildState
   3. Getting specific container from BuildState, Charts or Other containers (base image) always gives the same Container object, therefore changes to it are global and propagated.

3. Collect charts
   1. Parse kaapana_dir for Chart.yaml files (except build_ignore_patterns), create HelmChart objects and store them in the BuildState under charts_available. (Cannot resolve chart dependencies or collections yet, as at the time of chartfile processing, chart dependency or collcetion might not have been discovered yet!)
   2. For workflows and dags that are discovered, additionaly check operator images to reference them as used container in the chart
   3. Resolve dependency and collection (string, version) references into HelmCharts from available containers in BuildState
   4. Changes to the HelmChart are propagates similar to point 3 from Collect containers seen above
   5. Platform charts (should be only 1) have additionally collections and parse deployment_config.yaml file

4. Collect extensions
   1. Parse `data-processing/workflows` for `extension_manifest.json` files (except git-ignored files and build_ignore_patterns) and validate them. An invalid manifest is an error issue and the extension is skipped.
   2. Images in the DAG files with the version `{KAAPANA_BUILD_VERSION}` are resolved into Containers. Images with a fixed version are not built (warning). With `--lint-only`, no containers are collected, so this step is skipped.

5. Determine build targets
   1. platform_chart = BuildHelper.get_platform_chart()
   2. BuildHelper.generate_build_graph(platform_chart)
      1. Extensions are nodes below the platform chart. Their containers and the whole chain of local base images are nodes below the extension.
   3. BuildHelper.generate_build_tree(platform_chart)

6. Build ALL helm charts
   1. As helm charts are fast to build, we always build all charts.
   2. Building a chart means:
      1. Copy chart directory to the build directory where it belongs
         1. In case of collection-extension chart, it needs its container, that copies ready chart to be build in specific cwd. So for the chart.chart_containers[0].build_dir we set to the directory where charts/*.tgz of collection charts could be find.
      2. Lint chart if enabled
      3. Create .tgz file
         1. Only kaapana-admin-chart and dependencies of collection-extension chart are build (make_package)
      4. pushed to the registry - Only kaapana-admin-chart
   3. Charts are build in a specific order:
      1. Platform-chart
      2. Dependencies of platform-chart - recursively
      3. Collection of platform-chart - recursively
   4. Note: kaapana-platform-chart IS NOT a platform chart by definition, and never was. Removed deployment_config.yaml as it was never used and kaapana-type. If in the future there is a concept to use it as such, it can be changed.

7. Determine containers to build
   1. Select containers either: interactively or by using CLI
      1. If nothing is selected containers used by platform-chart and down the line are used
   2. Select containers either: by specifying charts, or container names directly.
      1. In case of charts directly used containers and containers used as a dependency are used.
      2. In case of container names only those are built
   3. Base images for selected containers also need to be in the selected containers. (utomatic expand is happening)
   4. An extension is selected when all its images are selected containers. An extension without images is only selected when no containers or charts were selected explicitly. So a build never selects an extension whose images it did not try to build.

8. Build and push containers
9. Process:
   1. Container without any local base images are transfered from waiting to the ready_queue.
   2. Thread picks task from ready_queue.
   3. When the tasks is finished it updates status of the Container is processed and check if any of the Container of the waiting queue have all their dependency ready (Failed, Built, etc.)
   4. Finishes when all tasks are finished.
   5. Every container is built using `docker build`; by default it is pushed afterwards with a separate `docker push`. With `--cache-from`/`--cache-to` (registry build cache, docker only) build and push happen together via `docker buildx build --push --builder kaapana-buildx`, and local-only base images are pushed to the registry too so the isolated builder can pull them back in. With `--docker-io-mirror`, the builder pulls docker.io images from the given mirrors first, and its own `moby/buildkit` image from the first mirror. With `--github-token` (or `KAAPANA_GITHUB_TOKEN`), every build gets the BuildKit secret `GIT_AUTH_TOKEN.github.com`, which BuildKit uses for git sources from github.com. Dockerfiles fetch GitHub repos with `ADD https://github.com/<org>/<repo>.git#<ref> <dest>` instead of `RUN git clone`. Without a token the fetches are anonymous. Every build also mounts the repo's `constraints/` dir as a build-context for pinning pip installs. With `--no-cache`, every build runs without the layer cache, and with `--pull-base-images` every external base image of the selected containers is pulled once before the first build (a failed pull stops the build), or with `--cache-from`/`--cache-to` every build gets `--pull`.

10. Package and push extensions
    1. Runs after the container build. After an `--exit-on-error` abort, the containers that were never processed stay NOT_BUILT, so their extensions are not published.
    2. An extension is only packaged if all its images ended as PUSHED or NOTHING_CHANGED (with `--build-only` also BUILT or BUILT_ONLY). Otherwise it is an error issue.
    3. The archive is written to `<build-dir>/extensions/`.
    4. With `--build-only` or `--push-to-microk8s`, nothing is pushed. Otherwise the archive is pushed to `<default-registry>/extensions` with the library behind `extensionctl`, with `REGISTRY_USER` and `REGISTRY_PW`. `--plain-http` selects HTTP.
    5. If the tag `<id>-v<version>` already exists, the manifest and the file digests are compared. The same content is skipped. Other content is an error issue, because the build never changes a published version.
    6. Without credentials, a push that the registry rejects is only a warning, which shows the command for a manual push.

11. OfflineInstaller
    - Just adapted, downloads snap, helm and containers into .tgz and .tar.

12. Stop build time, generate report about used images, charts, etc.
13. Run Security Reporting if flag enabled. I adapted the code but didn't included multi-threading as it was too complicated:
    1. Configuration Check
    2. sboms
    3. Vulnerability Check

# Improvements

- Documented code
  - Docstrings, comments, function and classes names
  - README

- Structured code
  - Properly defined and used staticmethods and classmethods (No method that is instance method is used as static or class method, as it was previously)
  - Removed dead code and boilerplate
  - Added Config and State classes that are shared, and it clear what type of data is accessed, compared to previous

- Linted code
  - Type Hinting and fixing all the issue now allows to use IDE to see where the issues with the code are properly.

- Chart Linting: With the help of fake_values.yaml, it is possible to lint all charts now. That discovered some issues with the charts that were fixed

- Build Order
  - Removed build rounds from build scripts
  - Instead using queueing containers with all ready base images (Failed, Built, skipped, etc.)
  - This theoreticalyl improves speed, when threads do not have to wait until end of the building round to be built, but immediately when base container is built added to the queue and picked up by thread worker.

# Future Work

- Introduce build_extension.sh helper to build extensions (Or collections?) and introduce a guide how to install them/ update them/ remove them
- Look at the pre-installation and create a dependency order, as kaapana-platform-chart should be always installed first before extension like code-server-chart are installed.
