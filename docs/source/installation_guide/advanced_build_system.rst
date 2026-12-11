.. _kaapana_build_system:

Advanced: How the build-system works
*************************************

.. note::
  | This section is **not** necessary for building, deploying or interacting with the platform. It provides a technical explanation of the steps performed by the build script.
  | For building the platform, refer to :ref:`build`.


Assuming the kaapana repository was cloned into the :code:`kaapana/` directory the build process is usually
started by executing

:code:`kaapana-build -u <registriy_username> -p <registry_password>`

inside :code:`kaapana/`.

.. important::
    | This document expects a basic knowledge of the following technologies
    | - Docker_
    | - Kubernetes_
    | - Helm_

Configuration steps
-------------------

First the path to the kaapana repository is determined by walking up from the installed CLI to the
nearest directory containing a :code:`.git` folder. This can be overridden with the flag
:code:`-kd, --kaapana-dir <path>` or the :code:`KAAPANA_DIR` environment variable.

The build is configured entirely through command-line flags and environment variables; there is no
YAML config file. Every flag has a matching environment variable (for example
:code:`--default-registry` / :code:`DEFAULT_REGISTRY`), and a :code:`.env` file placed in the
current working directory is loaded automatically. Options that are not set fall back to built-in
defaults. All resolved settings are merged and validated into a single :code:`BuildConfig` object
that is shared across the whole build. For the full list of options run :code:`kaapana-build --help`.

Directories for external sources are then checked for availability. They can be specified with the
flag :code:`-es, --external-source-dirs <dir>` (repeatable) or via the :code:`EXTERNAL_SOURCE_DIRS`
environment variable.


Collecting available images and charts
--------------------------------------

Before the build process is initiated all available :code:`Dockerfiles` are recursively collected from the kaapana repository directory and all directories specified as external sources.
For each found Dockerfile an instance of the helper class :code:`Container` is initialized.
This step also checks if all required local images are present in the collection of images.

.. hint::

  **Local images**

  Not all images are pushed to the registry.
  If the Dockerfile contains the line :code:`LABEL REGISTRY="local-only"` the image is build but not pushed to the specified registry.
  It is tagged as :code:`local-only/<image-name>:<version>`.
  Exception: with the registry build cache enabled (see below), local-only images get the same git-derived version as non-local images and are pushed to the default registry too, so the isolated cache builder can pull them back in.

In a similar manner the kaapana directory and all external source directories are scanned for :code:`Chart.yaml` files.
For each found file an instance of :code:`HelmChart` is initialized and if existing the .tgz file is removed.

Generating deployment scripts
-------------------------------

.. attention::
  **Generated deployment scripts have been removed**
  The build no longer generates deployment scripts. They were deprecated since Kaapana 0.6.0
  and are replaced by :term:`kaapanactl` — use :term:`kaapanactl` to deploy a platform.

.. hint::

  **Platform charts**

  Currently there are two platforms build by default i.e. the :code:`admin-platform` and the :code:`kaapana-platform`.
  Each platform is entirely packaged as a single helm chart i.e. the :code:`kaapana-admin-chart` and the :code:`kaapana-platform-chart`.
  Platform charts are specified by the annotation :code:`kaapana.ai/type: "platform"` in the :code:`Chart.yaml` file.

  A filter can be applied in order to build only a subset of platform-charts e.g. only the :code:`kaapana-platform-chart`.
  To do so use the command line flag :code:`-pf, --platform-filter <platform-chart-name>` or set the :code:`PLATFORM_FILTER` environment variable.


The actual build-proccess
-------------------------

The actual build-proccess consists of updating dependencies for helm charts, packaging and pushing helm charts and
of tagging, building and pushing images.
For each platform-chart that should be build the following steps are proccessed:

1. A dependecy tree of helm charts is generated
2. All helm charts in this tree are recursively packaged and the dependencies are updated, images associated with a chart are tagged in a uniform pattern
3. The platform-chart is packaged and pushed.
4. A list of images is generated in an order that allows to build them successively
5. All images in the list generated in step 4 are build and all non-local images are pushed to the registry (with the registry build cache enabled, build and push happen together and local images are pushed too, see the hint above)

.. hint::

    **Recursively proccessing charts**

    The basic component of step 2 is the static method :code:`build_platform(chart)` of the :code:`HelmChart` class.
    The method is first called for the platform-chart and then recursively for each chart it depends on.
    This way all charts of the dependency tree are proccessed in a depth-first approach.
    It updates dependencies, packages charts and tags images.
    (For special charts specified as *collections* also an image is build and pushed by this method.)


.. hint::

    **Collections**

    A collection can be identified with an image and a helm chart.
    In the scope of the build script a collection contains several charts as dependencies.
    The build scripts processes a collection by updating the dependencies for all charts and packaging all charts it depends on.

.. hint::
    **Caching**

    All packaged charts and all information regarding the build process like the log file or the dependecy trees are stored in :code:`kaapana/build/`.

.. hint::
    **Registry build cache**

    :code:`--cache-from`/:code:`--cache-to` (docker only) enable a registry-backed buildx cache via a dedicated :code:`kaapana-buildx` builder. See :code:`build_cli/README.md` or :code:`kaapana-build --help` for the flags.

.. hint::
    **GitHub token**

    Several Dockerfiles fetch their sources from GitHub with :code:`ADD https://github.com/<org>/<repo>.git#<ref>`.
    GitHub limits unauthenticated requests, so builds that fetch many repositories can fail with :code:`fatal: could not read Username for 'https://github.com'`.
    Pass a GitHub token with :code:`--github-token` or the environment variable :code:`KAAPANA_GITHUB_TOKEN` to authenticate these fetches.
    A token without any scopes is enough, because the repositories are public.
    The token reaches BuildKit as the secret :code:`GIT_AUTH_TOKEN.github.com`, so it is not stored in any image layer.
    An invalid or expired token makes every fetch fail.
    BuildKit runs these fetches itself, not in the build container, so :code:`--http-proxy` does not reach them in a plain :code:`docker build`.
    Behind a proxy, configure it for the Docker daemon, or use :code:`--cache-from`/:code:`--cache-to`, which pass :code:`--http-proxy` to the :code:`kaapana-buildx` builder.
    If :code:`--http-proxy` is set and the Docker daemon has no proxy, :code:`kaapana-build` stops before the build.
    With podman, :code:`kaapana-build` passes :code:`--http-proxy` to the build process, so no extra setup is needed.


.. _Docker: https://www.docker.com/
.. _Kubernetes: https://kubernetes.io/
.. _Helm: https://helm.sh/
