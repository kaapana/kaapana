import glob
import hashlib
import json
import os
import re
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from os.path import basename
from pathlib import Path
from typing import Dict, List, Tuple

import yaml
from kaapanapy.logger import get_logger
from kubernetes import client, config
from kubernetes.client.rest import ApiException

from . import helm_helper, schemas
from .config import settings, timeouts

logger = get_logger(__name__)
logger.warning("inside utils")

CHART_STATUS_UNDEPLOYED = "un-deployed"
CHART_STATUS_DEPLOYED = "deployed"
CHART_STATUS_FAILED = "failed"
CHART_STATUS_UNINSTALLING = "uninstalling"
CHART_STATUS_PENDING_INSTALL = "pending-install"
CHART_STATUS_PENDING_UPGRADE = "pending-upgrade"
CHART_STATUS_PENDING_ROLLBACK = "pending-rollback"
KUBE_STATUS_RUNNING = "running"
KUBE_STATUS_COMPLETED = "completed"
KUBE_STATUS_PENDING = "pending"
KUBE_STATUS_UNKNOWN = "unknown"

HELM_TRANSITIONAL_STATUSES = {
    CHART_STATUS_UNINSTALLING,
    CHART_STATUS_PENDING_INSTALL,
    CHART_STATUS_PENDING_UPGRADE,
    CHART_STATUS_PENDING_ROLLBACK,
}

# Helm label with the id of the project an app belongs to, see is_project_app.
PROJECT_LABEL = "kaapana.ai/project-id"
# Held by an auto-launch cycle and while uninstall_project_apps lists a project's apps.
# A cycle that read the project list before the project was archived so finishes its
# installs before the list is made; a later cycle skips the archived project.
project_apps_lock = threading.Lock()

charts_cached = None
charts_hashes = {}


def ensure_k8s_config():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def all_successful(status):
    successful = ["completed", "running", "deployed"]
    for i in status:
        if type(i) is not str or i.lower() not in successful:
            return "pending"

    return "yes"


def sha256sum(filepath):
    h = hashlib.sha256()
    b = bytearray(128 * 1024)
    mv = memoryview(b)
    with open(filepath, "rb", buffering=0) as f:
        for n in iter(lambda: f.readinto(mv), 0):
            h.update(mv[:n])
    return h.hexdigest()


def helm_search_repo(keywords_filter):
    logger.debug(f"in function: helm_search_repo, with filter {keywords_filter}")
    global charts_cached
    keywords_filter = set(keywords_filter)

    if check_modified() or charts_cached == None:
        logger.info("Charts modified -> generating new list.")
        helm_packages = [
            f for f in glob.glob(os.path.join(settings.helm_extensions_cache, "*.tgz"))
        ]
        charts_cached = {}
        for helm_package in helm_packages:
            chart = helm_helper.helm_show_chart(package=helm_package)
            if "keywords" in chart and (set(chart["keywords"]) & keywords_filter):
                charts_cached[f'{chart["name"]}-{chart["version"]}'] = chart

    return charts_cached


def helm_status(release_name, helm_namespace=settings.helm_namespace):
    """Returns the 'info' dict from 'helm status' or {} on failure."""
    logger.debug("in function: helm_status")
    success, stdout = helm_helper.execute_shell_command(
        f"{settings.helm_path} -n {helm_namespace} status {release_name} -o yaml"
    )
    if not success:
        logger.warning(f"Could not fetch helm status for: {release_name}")
        return {}
    result = next(yaml.load_all(stdout, yaml.FullLoader), None)
    if not isinstance(result, dict):
        logger.warning(f"Helm status returned no YAML result for: {release_name}")
        return {}
    return result.get("info", {})


def get_helm_status_name(release_name, helm_namespace=settings.helm_namespace) -> str:
    return helm_status(release_name, helm_namespace).get("status", "").lower()


def resolve_install_target(
    payload,
    values,
    helm_namespace,
    helm_command_addons,
    helm_cache_path,
    name,
    version,
    platforms,
):
    if not platforms and "global.helm_namespace" in payload["sets"]:
        helm_namespace = payload["sets"]["global.helm_namespace"]

    if platforms:
        # current workaround for avoiding the namespace conflict
        helm_namespace = "default"
        helm_command_addons = ""
        # for preinstall, set correct helm_namespace for charts
        if (
            "extension_params" in values
            and "helm_namespace" in values["extension_params"]
        ):
            eparams = values["extension_params"]
            payload["sets"]["global.helm_namespace"] = eparams["helm_namespace"][
                "default"
            ]
        # for preinstall, change path folder to extensions if doesn't exist
        curr_fpath = f"{helm_cache_path}/{name}-{version}.tgz"
        if (
            not os.path.exists(curr_fpath)
            and helm_cache_path == settings.helm_platforms_cache
        ):
            helm_cache_path = settings.helm_extensions_cache

    return helm_namespace, helm_command_addons, helm_cache_path


CHART_INSTALL_ACTION_INSTALL = "install"
CHART_INSTALL_ACTION_DELETE_THEN_INSTALL = "delete_then_install"
CHART_INSTALL_ACTION_SKIP = "skip"
CHART_INSTALL_ACTION_BLOCK = "block"
CHART_INSTALL_ACTIONS = {
    CHART_INSTALL_ACTION_INSTALL,
    CHART_INSTALL_ACTION_DELETE_THEN_INSTALL,
    CHART_INSTALL_ACTION_SKIP,
    CHART_INSTALL_ACTION_BLOCK,
}
CHART_INSTALL_MESSAGE_ALREADY_INSTALLED = "Chart is already installed"


def decide_install_action(status_name, keywords, helm_delete_prefix):
    if "kaapanamultiinstallable" in keywords:
        return (
            CHART_INSTALL_ACTION_INSTALL,
            "Installing again since its kaapanamultiinstallable",
        )

    if helm_delete_prefix:
        return (
            CHART_INSTALL_ACTION_DELETE_THEN_INSTALL,
            "Deleting and then installing again!",
        )

    if status_name == "":
        return CHART_INSTALL_ACTION_INSTALL, "No previous installations were found"

    if status_name == CHART_STATUS_DEPLOYED:
        return CHART_INSTALL_ACTION_SKIP, CHART_INSTALL_MESSAGE_ALREADY_INSTALLED

    if status_name == CHART_STATUS_FAILED:
        return (
            CHART_INSTALL_ACTION_BLOCK,
            "Chart is in failed state and must be cleaned up before reinstalling",
        )

    if status_name in HELM_TRANSITIONAL_STATUSES:
        return (
            CHART_INSTALL_ACTION_BLOCK,
            f"Chart is in Helm transitional state '{status_name}' and must settle or be cleaned up before reinstalling",
        )

    return (
        CHART_INSTALL_ACTION_BLOCK,
        f"Chart is in unsupported Helm state '{status_name}'",
    )


def is_project_app(release_name, params) -> bool:
    """
    Whether the release is an app of one project, which uninstall_project_apps stops
    before the project's data is deleted. `params` holds the platform's and the
    chart's globals and the extension_params, not the payload's own "sets".
    """
    # An app a workflow started passes its project id in "sets" and is left out:
    # uninstalled, it would count as finished by the user, and the workflow would go
    # on with its next step while the project is deleted.
    if not re.fullmatch(r"[0-9a-f-]{36}", str(params.get("global.project_id"))):
        return False
    # The project-namespace release is named after the namespace and holds what the
    # apps need, so it is uninstalled after them.
    if release_name == params.get("global.project_namespace"):
        return False
    # custom-registry-chart: a login for the whole platform, whichever project was
    # selected when it was added.
    return params.get("global.secret_scope") != "Service-Secret"


def build_helm_install_preflight(
    payload,
    helm_namespace=settings.helm_namespace,
    helm_command_addons="",
    helm_command_suffix="",
    helm_delete_prefix="",
    helm_cache_path=None,
    platforms=False,
):
    helm_cache_path = helm_cache_path or settings.helm_extensions_cache
    if platforms:
        assert (
            settings.helm_platforms_cache is not None
        ), f"HELM_PLATFORMS_CACHE is not defined"
        helm_cache_path = settings.helm_platforms_cache

    name = payload["name"]
    version = payload["version"]

    release_values = helm_helper.helm_get_values(
        settings.release_name, helm_namespace="default"
    )

    default_sets = {}
    if "global" in release_values:
        for k, v in release_values["global"].items():
            default_sets[f"global.{k}"] = v
    default_sets.pop("global.preinstall_extensions", None)
    default_sets.pop("global.kaapana_collections", None)
    # kube-helm's own settings; the list join below cannot serialize their dicts.
    default_sets.pop("global.auto_launch_project_apps", None)
    default_sets.pop("global.auto_launch_exclude_projects", None)

    if "extension_params" in payload:
        logger.debug(f"found extension_params in payload {payload['extension_params']}")
        for key, value in payload["extension_params"].items():
            if (";" not in key) and (";" not in str(value)):
                default_sets.update({f"global.{key}": value})

    logger.debug("Using default sets")
    logger.debug(json.dumps(default_sets, indent=4, sort_keys=True))

    # get chart's values and keywords
    if name in ["pull-docker-chart", "update-collections-chart"]:
        logger.debug(payload)
        values = {}
        keywords = payload["keywords"] if "keywords" in payload else []
    else:
        values = helm_helper.helm_show_values(
            name=name, version=version, platforms=platforms
        )
        if "keywords" not in payload:
            chart = helm_helper.helm_show_chart(
                name=name, version=version, platforms=platforms
            )
            if "keywords" in chart:
                keywords = chart["keywords"]
            else:
                keywords = []
        else:
            keywords = payload["keywords"]

    if "global" in values:
        for key, value in values["global"].items():
            if isinstance(value, str) and value != "":
                default_sets.update({f"global.{key}": value})
            elif isinstance(value, list) and value:
                for idx, obj in enumerate(value):
                    if isinstance(obj, dict):
                        # more keys to be parsed since this is a sub-dictionary
                        for k, v in obj.items():
                            default_sets[f"global.{key}[{idx}].{k}"] = v
                    else:
                        default_sets[f"global.{key}[{idx}]"] = obj

    if "sets" not in payload:
        payload["sets"] = default_sets
    else:
        for key, value in default_sets.items():
            if key not in payload["sets"] or payload["sets"][key] == "":
                payload["sets"].update({key: value})

    if "release_name" in payload:
        release_name = payload["release_name"]
    elif "kaapanamultiinstallable" in keywords:
        # add suffix to a multiinstallable instance of extension if 'suffix_param_key' exists in values.yaml
        suffix = secrets.token_hex(10)
        suffix_param = default_sets.get("global.suffix_param_key")
        if suffix_param is not None:
            logger.info(f"suffix_param exists {suffix_param=}")
            suffix = default_sets[f"global.{suffix_param}"][:20]  # get first 20 chars
        release_name = f"{name}-{suffix}"
        logger.info(f"suffixed {release_name=}")
    else:
        release_name = name

    helm_namespace, helm_command_addons, helm_cache_path = resolve_install_target(
        payload,
        values,
        helm_namespace,
        helm_command_addons,
        helm_cache_path,
        name,
        version,
        platforms,
    )

    status_name = get_helm_status_name(release_name, helm_namespace)
    install_action, install_message = decide_install_action(
        status_name, keywords, helm_delete_prefix
    )
    logger.info(install_message)

    helm_sets = ""
    if "sets" in payload:
        for key, value in payload["sets"].items():
            if isinstance(value, str):
                value = (
                    str(value)
                    .replace(",", r"\,")
                    .replace("'", r"'\"'")
                    .replace(" ", r"")
                    .replace(" ", r"")
                    .replace("{", r"\{")
                    .replace("}", r"\}")
                )
                helm_sets = helm_sets + f" --set-string {key}='{value}'"
            elif isinstance(value, list):
                val = "{" + ",".join(value) + "}"
                helm_sets = helm_sets + f" --set '{key}={val}'"
            else:
                helm_sets = helm_sets + f" --set {key}='{value}'"

    labels = ""
    for i, kw in enumerate(keywords):
        if i == 0:
            labels = "--labels '"
        labels += f"kaapana.ai/{kw}=True,"
        if i == len(keywords) - 1:
            labels = labels[:-1] + "'"
    if is_project_app(release_name, default_sets):
        labels += f" --labels '{PROJECT_LABEL}={default_sets['global.project_id']}'"

    # make the whole command
    helm_command = f"{settings.helm_path} -n {helm_namespace} install {helm_command_addons} {release_name} {helm_sets} {labels} {helm_cache_path}/{name}-{version}.tgz -o json {helm_command_suffix}"

    return {
        "should_install": install_action
        in {
            CHART_INSTALL_ACTION_INSTALL,
            CHART_INSTALL_ACTION_DELETE_THEN_INSTALL,
        },
        "install_action": install_action,
        "install_message": install_message,
        "keywords": keywords,
        "release_name": release_name,
        "helm_command": helm_command,
        "helm_namespace": helm_namespace,
        "status_name": status_name,
    }


def wait_for_release_state_change(
    release_name,
    helm_namespace,
    previous_status,
    checks=None,
    interval_seconds=None,
):
    if checks is None:
        checks = timeouts.helm_release_status_check_count
    if interval_seconds is None:
        interval_seconds = timeouts.helm_release_status_check_interval

    logger.info(
        f"Waiting for Helm release {release_name} in namespace {helm_namespace} to leave state '{previous_status}' "
        f"for up to {checks} checks every {interval_seconds}s"
    )
    status_name = previous_status
    for attempt in range(1, checks + 1):
        time.sleep(interval_seconds)
        status_name = get_helm_status_name(release_name, helm_namespace)
        logger.debug(
            f"Helm release {release_name} state check {attempt}/{checks}: '{status_name}'"
        )
        if status_name != previous_status:
            break
    logger.info(f"Helm release {release_name} state after waiting: '{status_name}'")
    return status_name


def run_supervised_uninstall(
    release_name,
    helm_namespace,
    status_name,
    shell=True,
    blocking=True,
    platforms=False,
):
    deletion_timeout = (
        timeouts.helm_deletion_platform_timeout
        if platforms
        else timeouts.helm_deletion_timeout
    )
    logger.info(
        f"Running supervised uninstall for {release_name} in namespace {helm_namespace} "
        f"from state '{status_name}' with timeout {deletion_timeout}s"
    )
    uninstall_cmd = (
        f"{settings.helm_path} -n {helm_namespace} uninstall {release_name} "
        f"--wait --timeout {deletion_timeout}s"
    )
    success, stdout = helm_helper.execute_shell_command(
        uninstall_cmd, shell=shell, blocking=blocking
    )
    if not success:
        logger.warning(
            f"Normal uninstall failed for {release_name}: {stdout}. Checking release state before fallback."
        )

    status_name = wait_for_release_state_change(
        release_name, helm_namespace, status_name
    )
    if status_name == "":
        logger.info(f"Release {release_name} was removed by normal uninstall")
        return True, ""

    if status_name == CHART_STATUS_UNINSTALLING:
        logger.warning(
            f"Release {release_name} is still uninstalling after normal uninstall; retrying with --no-hooks"
        )
        no_hooks_cmd = f"{settings.helm_path} -n {helm_namespace} uninstall {release_name} --no-hooks"
        success, stdout = helm_helper.execute_shell_command(
            no_hooks_cmd, shell=shell, blocking=blocking
        )
        if not success:
            logger.warning(
                f"Fallback uninstall with --no-hooks failed for {release_name}: {stdout}"
            )
            return False, stdout

        status_name = wait_for_release_state_change(
            release_name, helm_namespace, status_name
        )
        if status_name == "":
            logger.info(
                f"Release {release_name} was removed after --no-hooks uninstall"
            )
            return True, ""

    logger.warning(
        f"Supervised uninstall could not recover release {release_name}; final state/result: '{status_name}'"
    )
    return False, status_name


def supervised_helm_install(
    payload,
    helm_namespace=settings.helm_namespace,
    helm_command_addons="",
    helm_command_suffix="",
    helm_delete_prefix="",
    shell=True,
    helm_cache_path=None,
    update_state=True,
    blocking=True,
    platforms=False,
):
    """Wraps and calls helm_install with extra preflight and recovery for failed or transitional Helm states."""
    install_kwargs = {
        "payload": payload,
        "helm_namespace": helm_namespace,
        "helm_command_addons": helm_command_addons,
        "helm_command_suffix": helm_command_suffix,
        "helm_delete_prefix": helm_delete_prefix,
        "shell": shell,
        "helm_cache_path": helm_cache_path,
        "update_state": update_state,
        "blocking": blocking,
        "platforms": platforms,
    }

    preflight = build_helm_install_preflight(
        payload,
        helm_namespace=helm_namespace,
        helm_command_addons=helm_command_addons,
        helm_command_suffix=helm_command_suffix,
        helm_delete_prefix=helm_delete_prefix,
        helm_cache_path=helm_cache_path,
        platforms=platforms,
    )

    logger.info(
        f"Supervised Helm install preflight for {preflight['release_name']}: "
        f"action={preflight['install_action']}, status='{preflight['status_name']}', "
        f"namespace={preflight['helm_namespace']}, platforms={platforms}"
    )

    if preflight["should_install"]:
        logger.info(
            f"Supervised Helm install executing directly for {preflight['release_name']}"
        )
        return helm_install(preflight=preflight, **install_kwargs)

    release_name = preflight["release_name"]
    message = preflight["install_message"]
    status_name = preflight["status_name"]
    effective_namespace = preflight["helm_namespace"]

    if preflight["install_action"] == CHART_INSTALL_ACTION_SKIP:
        logger.info(f"Supervised Helm install skipping {release_name}: {message}")
        return False, message, "", release_name, ""

    if status_name in HELM_TRANSITIONAL_STATUSES:
        logger.info(
            f"Release {release_name} is in transitional state '{status_name}', waiting before recovery"
        )
        status_name = wait_for_release_state_change(
            release_name, effective_namespace, status_name
        )
        if status_name == "":
            logger.info(
                f"Release {release_name} disappeared while waiting; retrying install"
            )
            return helm_install(**install_kwargs)
        if status_name == CHART_STATUS_DEPLOYED:
            logger.info(
                f"Release {release_name} became deployed while waiting; treating as already installed"
            )
            return (
                False,
                CHART_INSTALL_MESSAGE_ALREADY_INSTALLED,
                "",
                release_name,
                "",
            )

    if status_name in HELM_TRANSITIONAL_STATUSES or status_name == CHART_STATUS_FAILED:
        logger.info(
            f"Attempting supervised recovery for {release_name} from state '{status_name}'"
        )
        success, uninstall_result = run_supervised_uninstall(
            release_name,
            effective_namespace,
            status_name,
            platforms=platforms,
        )
        if not success:
            logger.warning(
                f"Supervised recovery failed for {release_name}: {uninstall_result}"
            )
            return (
                False,
                f"Chart could not be recovered from Helm state '{uninstall_result}'",
                "",
                release_name,
                "",
            )

        logger.info(
            f"Supervised recovery succeeded for {release_name}; retrying install"
        )
        return helm_install(**install_kwargs)

    logger.info(
        f"Supervised Helm install returning without install for {release_name}: {message}"
    )
    return False, message, "", release_name, ""


def collect_helm_deployments(helm_namespace=settings.helm_namespace):
    success, stdout = helm_helper.execute_shell_command(
        f"{settings.helm_path} -n {helm_namespace} ls --deployed --pending --failed --uninstalling --superseded -o json"
    )
    if success:
        namespace_deployments = json.loads(stdout)
        deployed_charts_dict = {}
        for chart in namespace_deployments:
            if chart["chart"] not in deployed_charts_dict:
                deployed_charts_dict[chart["chart"]] = [chart]
            else:
                deployed_charts_dict[chart["chart"]].append(chart)

        return deployed_charts_dict

    else:
        return []


def helm_prefetch_extension_docker(helm_namespace=settings.helm_namespace):
    # pull docker image (helm install --dry-run) for all extensons. For dags, install and delete charts

    # regex = r'image: ([\w\-\.]+)(\/[\w\-\.]+|)\/([\w\-\.]+):([\w\-\.]+)'
    regex = r"image:[\s|\"|']+(.*)\/([\w\-\.]+):([\w\-\.]+)"
    logger.debug("in function: helm_prefetch_extension_docker")
    extensions = helm_search_repo(
        keywords_filter=["kaapanaapplication", "kaapanaint", "kaapanaworkflow"]
    )
    installed_release_names = []
    dags = []
    image_dict = {}
    logger.debug(f"helm_search_repo returned {extensions=}")
    for chart_name, chart in extensions.items():
        if (
            os.path.isfile(f"{settings.helm_extensions_cache}/{chart_name}.tgz")
            is not True
        ):
            logger.warning(f"{chart_name} not found")
            continue
        payload = {
            "name": chart["name"],
            "version": chart["version"],
            "keywords": chart["keywords"],
            "release_name": f"prefetch-dag-chart-{secrets.token_hex(10)}",  # , f"p-{chart_name}",
        }

        if "kaapanaworkflow" in chart["keywords"]:
            dags.append(payload)
        else:
            logger.info(f"Prefetching app {chart_name}")
            if helm_status(payload["name"]):
                logger.info(f'Skipping {payload["name"]} since it is already installed')
                continue
            success, stdout, helm_result_dict, _, _ = helm_install(
                payload, helm_command_addons="--dry-run", shell=True
            )
            manifest = helm_result_dict["manifest"]
            matches = re.findall(regex, manifest)
            if matches:
                for match in matches:
                    docker_registry_url = match[0]
                    docker_image = match[1]
                    docker_version = match[2]
                    image_dict.update(
                        {
                            f"{docker_registry_url}/{docker_image}:{docker_version}": {
                                "docker_registry_url": docker_registry_url,
                                "docker_image": docker_image,
                                "docker_version": docker_version,
                            }
                        }
                    )

    logger.debug(f"{image_dict=}")
    for name, payload in image_dict.items():
        release_name = f"pull-docker-chart-{secrets.token_hex(10)}"
        success, helm_result_dict = pull_docker_image(
            release_name, blocking=True, **payload
        )
        if success:
            installed_release_names.append(release_name)
        else:
            helm_delete(release_name=release_name, release_version=chart["version"])

    logger.debug(f"prefetch dags list {dags}")
    for dag in dags:
        logger.info(f'Prefetching DAG {dag["name"]}')
        dag["sets"] = {"action": "prefetch"}
        if helm_status(dag["name"]):
            logger.info(f'Skipping {dag["name"]} since it is already installed')
            continue
        helm_command_suffix = f'--wait --atomic --timeout={timeouts.helm_pull_container_timeout}s; sleep 10; {settings.helm_path} -n {helm_namespace} delete {dag["release_name"]}'
        success, stdout, helm_result_dict, release_name, _ = helm_install(
            dag, helm_command_suffix=helm_command_suffix, shell=True
        )
        installed_release_names.append(release_name)

    return installed_release_names


def pull_docker_image(
    release_name,
    docker_image,
    docker_version,
    docker_registry_url,
    helm_namespace=settings.helm_namespace,
    shell=True,
    blocking=False,
):
    logger.info(
        f"Pulling {docker_registry_url}/{docker_image}:{docker_version} , shell={shell}"
    )

    helper_chart_file = list(
        Path(settings.helm_helpers_cache).glob("pull-docker-chart-*.tgz")
    )[0]
    helper_chart_version = helper_chart_file.name.removeprefix(
        "pull-docker-chart-"
    ).removesuffix(".tgz")

    payload = {
        "name": "pull-docker-chart",
        "version": helper_chart_version,
        "sets": {
            "registry_url": docker_registry_url or os.getenv("REGISTRY_URL"),
            "image": docker_image,
            "version": docker_version,
        },
        "release_name": release_name,
    }

    helm_command_suffix = f"--wait --atomic --timeout {timeouts.helm_pull_container_timeout}s; sleep 10; {settings.helm_path} -n {helm_namespace} delete {release_name}"
    success, stdout, helm_result_dict, _, _ = helm_install(
        payload,
        helm_command_suffix=helm_command_suffix,
        helm_cache_path=settings.helm_helpers_cache,
        shell=shell,
        update_state=False,
        blocking=blocking,
    )

    return success, helm_result_dict


def helm_install(
    payload,
    helm_namespace=settings.helm_namespace,
    helm_command_addons="",
    helm_command_suffix="",
    helm_delete_prefix="",
    shell=True,
    helm_cache_path=None,
    update_state=True,
    blocking=True,
    platforms=False,
    execute_cmd=True,
    preflight=None,
) -> Tuple[bool, str, dict, str, str]:
    # TODO: must be shell=False as default
    """

    Args:
        payload (_type_):
        helm_namespace (_type_, optional): . Defaults to settings.helm_namespace.
        helm_command_addons (str, optional): . Defaults to ''.
        helm_command_suffix (str, optional): . Defaults to ''.
        helm_delete_prefix (str, optional): . Defaults to ''.
        shell (bool, optional): Run command process with or without shell. Defaults to True.
        helm_cache_path (_type_, optional): _description_. Defaults to None.
        update_state (bool, optional): Whether to update global_extension_states. Defaults to True.
        blocking (bool, optional): Run helm install command in a blocking or non-blocking way. Defaults to True.

    Returns:
        Tuple[bool, str, dict, str, str]: success, stdout, helm_result_dict, release_name, helm_command
    """
    logger.debug(f"in function: helm_install with {payload=}, {shell=}")
    version = payload["version"]
    if preflight is None:
        preflight = build_helm_install_preflight(
            payload,
            helm_namespace=helm_namespace,
            helm_command_addons=helm_command_addons,
            helm_command_suffix=helm_command_suffix,
            helm_delete_prefix=helm_delete_prefix,
            helm_cache_path=helm_cache_path,
            platforms=platforms,
        )
    if not preflight["should_install"]:
        return False, preflight["install_message"], "", preflight["release_name"], ""

    keywords = preflight["keywords"]
    release_name = preflight["release_name"]
    helm_command = preflight["helm_command"]
    if not execute_cmd:
        return True, "", keywords, release_name, helm_command

    skip_check = False
    if helm_command_suffix != "":
        skip_check = True
    if helm_delete_prefix != "":
        success, stdout = helm_helper.execute_shell_command(
            helm_delete_prefix, shell=shell, blocking=blocking, skip_check=skip_check
        )
        if not success:
            logger.error(
                f"helm delete prefix failed: cmd={helm_delete_prefix} success={success} stdout={stdout}"
            )
    if platforms:
        timeout = (
            timeouts.helm_install_platform_timeout
        )  # plaforms usually take longer due to multiple sub-charts involved
    else:
        timeout = timeouts.helm_install_timeout
    success, stdout = helm_helper.execute_shell_command(
        helm_command, shell=shell, blocking=blocking, timeout=timeout
    )

    helm_result_dict = {}
    if blocking and success:
        for item in helm_helper.global_extensions_list:
            if item["releaseName"] == release_name and item["version"] == version:
                item["successful"] = KUBE_STATUS_PENDING
        if len(stdout.splitlines()) > 1:
            logger.warning(
                "std output has multiple lines, more than one helm command is run"
            )
        helm_result_dict = json.loads(stdout.splitlines()[0])

    if success and update_state and version is not None:
        helm_helper.update_extension_state(
            schemas.ExtensionStateUpdate.construct(
                extension_name=release_name,
                extension_version=version,
                state=schemas.ExtensionStateType.INSTALLED,
                multiinstallable=(
                    True if "kaapanamultiinstallable" in keywords else False
                ),
            )
        )

    return success, stdout, helm_result_dict, release_name, helm_command


async def helm_delete_cmd_run_async(release_name, version, cmd, multiinstallable):
    success, stdout = await helm_helper.exec_shell_cmd_async(
        cmd, shell=True, timeout=timeouts.helm_deletion_timeout
    )

    if success and version is not None:
        helm_helper.update_extension_state(
            schemas.ExtensionStateUpdate.construct(
                extension_name=release_name,
                extension_version=version,
                state=schemas.ExtensionStateType.NOT_INSTALLED,
                multiinstallable=multiinstallable,
            )
        )

    return success, stdout


async def helm_install_cmd_run_async(release_name, version, cmd, keywords):
    success, stdout = await helm_helper.exec_shell_cmd_async(
        cmd, shell=True, timeout=timeouts.helm_install_timeout
    )

    if success and version is not None:
        helm_helper.update_extension_state(
            schemas.ExtensionStateUpdate.construct(
                extension_name=release_name,
                extension_version=version,
                state=schemas.ExtensionStateType.INSTALLED,
                multiinstallable=(
                    True if "kaapanamultiinstallable" in keywords else False
                ),
            )
        )

    return success, stdout


def helm_delete(
    release_name,
    helm_namespace=settings.helm_namespace,
    release_version=None,
    helm_command_addons="",
    update_state=True,
    multiinstallable=False,
    platforms=False,
    execute_cmd=True,
):
    # release version only important for extensions charts
    cached_extension = []
    if platforms:
        cached_extension = [
            x
            for x in helm_helper.global_platforms_list
            if x["releaseName"] == release_name
        ]
    else:
        cached_extension = [
            x
            for x in helm_helper.global_extensions_list
            if x["releaseName"] == release_name
        ]

    if len(cached_extension) > 1:
        logger.warning(f"Found more than one matching extensions for {release_name=}")

    # if len(cached_extension) == 1:
    #     ext = cached_extension[0]
    #     versions = ext.available_versions
    #     version_items = list(versions.items())
    #     dep = None
    #     if len(version_items) > 0:
    #         dep = version_items[0][1]
    #     if release_version is not None:
    #         dep = versions[release_version]
    #     if dep is not None:
    #         if len(dep.deployments) > 0:
    #             release_name = dep.deployments[0].helm_info.name

    # if ext.multiinstallable == "yes":
    #     release_name = dep.deployments[0].helm_info.name

    # delete version
    helm_command = f"{settings.helm_path} -n {helm_namespace} uninstall {helm_command_addons} {release_name}"

    if not execute_cmd:
        return False, helm_command

    # run blocking if deleting a platform
    if platforms:
        timeout = timeouts.helm_deletion_platform_timeout
    else:
        timeout = timeouts.helm_deletion_timeout
    success, stdout = helm_helper.execute_shell_command(
        helm_command, shell=True, blocking=platforms, timeout=timeout
    )
    if success:
        if release_version is not None:
            for item in helm_helper.global_extensions_list:
                if (
                    item["releaseName"] == release_name
                    and item["version"] == release_version
                ):
                    item["successful"] = "pending"
    else:
        logger.warning(
            f"Something went wrong during the uninstallation of {release_name}:{release_version}"
        )
        s = """"""
        for line in stdout.splitlines():
            s += line + "\n"
        s = s[:-1]
        logger.warning(s)

        # handle 'Hook post-delete <hook-yaml-path> failed, jobs.batch <remove-job> already exists scenarios'
        if "post-delete" in stdout:
            logger.info(
                f"detected post-delete error during helm uninstall stdout: {stdout}"
            )
            cmd = f"{settings.helm_path} -n {helm_namespace} ls --deployed --pending -o json"
            helm_success, helm_stdout = helm_helper.execute_shell_command(cmd)
            if not helm_success:
                err = f"Failed to run {cmd}, uninstall error: {stdout}"
                logger.error(err)
                return False, err

            json_out = json.loads(helm_stdout)
            logger.debug(f"json output for helm ls {json_out=}")

            # check whether the release still exists in deployed charts
            found = False
            for release in json_out:
                if release["name"] == release_name:
                    logger.debug(
                        f"found the release in helm ls results, release: {release}"
                    )
                    found = True
                    break
            if not found:
                logger.debug(f"{release_name} is not found in deployed helm charts")
                success = True

    if success and update_state and release_version is not None:
        helm_helper.update_extension_state(
            schemas.ExtensionStateUpdate.construct(
                extension_name=release_name,
                extension_version=release_version,
                state=schemas.ExtensionStateType.NOT_INSTALLED,
                multiinstallable=multiinstallable,
            )
        )

    return success, stdout


class ProjectAppsUninstallFailed(Exception):
    pass


def uninstall_project_apps(project_id: str) -> List[str]:
    """
    Uninstall every app that is_project_app assigns to the project and wait until its
    pods are gone, since an app that still runs can write to the project's data again.
    Returns the names of the releases; raises ProjectAppsUninstallFailed if one could
    not be uninstalled.
    """
    helm = f"{settings.helm_path} -n {settings.helm_namespace}"
    with project_apps_lock:
        success, stdout = helm_helper.execute_shell_command(
            f"{helm} ls --all --selector {PROJECT_LABEL}={project_id} -o json"
        )
    if not success:
        raise ProjectAppsUninstallFailed(f"could not list the apps: {stdout}")
    releases = [release["name"] for release in json.loads(stdout)]

    def uninstall(release_name):
        # With background deletion, helm's default, --wait returns as soon as the
        # deployment is gone, while its pods still run.
        return helm_helper.execute_shell_command(
            f"{helm} uninstall --wait --cascade foreground "
            f"--timeout {timeouts.helm_deletion_project_app_timeout}s {release_name}"
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(zip(releases, pool.map(uninstall, releases)))
    failed = {
        name: stdout
        for name, (success, stdout) in results.items()
        # Gone already: uninstalled by someone else since the list was made.
        if not success and "Release not loaded" not in stdout
    }
    if failed:
        raise ProjectAppsUninstallFailed(f"could not uninstall {failed}")
    logger.info(f"Uninstalled the apps of project {project_id}: {releases}")
    return releases


class NamespaceDeleteRefused(Exception):
    pass


class NamespaceDeleteForbidden(Exception):
    pass


def delete_namespace(namespace: str) -> str:
    """
    Start deleting the namespace and everything in it, without waiting for it to be
    gone. A namespace that does not exist or is already being deleted counts as
    deleted. Returns a short message saying which case applied.
    """
    if (
        not isinstance(namespace, str)
        or not namespace
        or namespace in (settings.helm_namespace, "default")
        or namespace.startswith("kube-")
    ):
        raise NamespaceDeleteRefused(f"Refusing to delete namespace {namespace!r}")

    ensure_k8s_config()
    try:
        client.CoreV1Api().delete_namespace(namespace)
    except ApiException as e:
        if e.status == 404:
            logger.info(f"Namespace {namespace} does not exist, nothing to delete")
            return f"Namespace {namespace} is already gone"
        if e.status == 409:
            # Kubernetes answers a repeated delete of a terminating namespace with 409.
            logger.info(f"Namespace {namespace} is already being deleted")
            return f"Namespace {namespace} is already being deleted"
        if e.status == 403:
            raise NamespaceDeleteForbidden(
                f"Not allowed to delete namespace {namespace}: {e.reason}"
            ) from e
        raise
    logger.info(f"Started deleting namespace {namespace}")
    return f"Started deleting namespace {namespace}"


def helm_ls(helm_namespace=settings.helm_namespace, release_filter="", label_filter=""):
    """
    Returns all charts under namespace (in all states) after applying the filter
    """
    # TODO: run subprocess via execute function and with shell=False
    try:
        if release_filter != "":
            release_filter = f"--filter {release_filter}"
        if label_filter != "":
            label_filter = f"--selector {label_filter}"
        resp = subprocess.check_output(
            f'{os.environ["HELM_PATH"]} ls -n {helm_namespace} {release_filter} {label_filter}  --deployed --pending --failed --uninstalling -o json',
            stderr=subprocess.STDOUT,
            shell=True,
        )
        return json.loads(resp)
    except Exception as e:
        logger.error(f"Error when running helm ls: {e}")
        return []


def check_modified():
    global charts_hashes
    helm_packages = [
        f for f in glob.glob(os.path.join(settings.helm_extensions_cache, "*.tgz"))
    ]
    modified = False
    new_charts_hashes = {}
    for helm_package in helm_packages:
        chart_hash = sha256sum(filepath=helm_package)
        if (
            helm_package not in charts_hashes
            or chart_hash != charts_hashes[helm_package]
        ):
            logger.warning(f"Chart {basename(helm_package)} has been modified!")
            modified = True
        new_charts_hashes[helm_package] = chart_hash
    charts_hashes = new_charts_hashes
    return modified


def cure_invalid_name(name, regex, max_length=None):
    def _regex_match(regex, name):
        if re.fullmatch(regex, name) is None:
            invalid_characters = re.sub(regex, "", name)
            for c in invalid_characters:
                name = name.replace(c, "")
            logger.warning(
                f"Your name does not fullfill the regex {regex}, we adapt it to {name} to work with Kubernetes"
            )
        return name

    name = _regex_match(regex, name)
    if max_length is not None and len(name) > max_length:
        name = name[:max_length]
        logger.warning(
            f"Your name is too long, only {max_length} character are allowed, we will cut it to {name} to work with Kubernetes"
        )
    name = _regex_match(regex, name)
    return name


def execute_update_extensions():
    """
    Returns:
        install_error (bool): Whether there was an error during the installation
        message (str): Describes the state of execution
    """
    logger.debug(f"in function: execute_update_extensions")
    chart = {"name": "update-collections-chart", "version": "0.0.0"}
    logger.info(f"chart info for update extensions {chart['name']}, {chart['version']}")
    payload = {k: chart[k] for k in ("name", "version")}

    install_error = False
    message = f"No kaapana_collections defined..."
    logger.info(
        f"split kaapana collections {settings.kaapana_collections.split(';')[:-1]}"
    )
    for idx, kube_helm_collection in enumerate(
        settings.kaapana_collections.split(";")[:-1]
    ):
        logger.debug(f"kube_helm_collection {kube_helm_collection}")
        release_name = cure_invalid_name(
            "-".join(kube_helm_collection.split("/")[-1].split(":")),
            r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*",
            max_length=53,
        )
        payload.update(
            {
                "release_name": release_name,
                "sets": {"kube_helm_collection": kube_helm_collection},
            }
        )

        if not helm_status(release_name):
            logger.info(f"Installing {release_name}")
            success, _, _, _, _ = helm_install(
                payload,
                helm_cache_path=settings.helm_collections_cache,
                shell=True,
                update_state=False,
            )
            if success:
                message = f"Successfully updated the extensions"
                logger.info(message)
            else:
                message = f"We had troubles updating the extensions"
                install_error = True
                helm_delete(release_name, update_state=False)
                logger.warning(message)
        else:
            logger.info("helm deleting and reinstalling")
            helm_delete_prefix = f"{settings.helm_path} -n {settings.helm_namespace} uninstall {release_name} --wait --timeout 5m"
            success, _, _, _, _ = helm_install(
                payload,
                helm_delete_prefix=helm_delete_prefix,
                helm_command_addons="--wait",
                helm_cache_path=settings.helm_collections_cache,
                shell=True,
                update_state=False,
            )
            if success:
                message = f"Successfully updated the extensions"
                logger.info(message)
            else:
                install_error = True
                helm_delete(release_name, update_state=False)
                message = f"We had troubles updating the extensions"
                logger.error(message)

    return install_error, message


def get_active_apps_from_ingresses(
    annotation_filters: List[Dict[str, str]],
) -> List[schemas.ActiveApplication]:
    """
    Get active applications in the cluster by filtering ingresses that match the given annotation filters.
    Returns a list of ActiveApplication objects with the project inferred from ingress paths or, if needed, the deployed Helm values.
    Args:
        annotation_filters  List[Dict[str, str]]: A list of dicts to filter by annotations. An ingress matches if **any** filter dict matches (OR logic).
    Returns:
        List[schemas.ActiveApplication]: A list of ActiveApplication objects.
    Raises:
        kubernetes.client.exceptions.ApiException: If there is an error while fetching the ingresses.
    """

    def _extract_project_name(path: str) -> str:
        match = re.match(r"^/applications/project/([^/]+)/release/[^/]+/?", path)
        if match:
            return match.group(1)
        return ""

    ensure_k8s_config()
    networking_v1 = client.NetworkingV1Api()

    res: List[schemas.ActiveApplication] = []
    ingresses = networking_v1.list_ingress_for_all_namespaces().items

    for ingress in ingresses:
        annotations = ingress.metadata.annotations or {}

        # check if ingress matches any of the filter dicts (OR logic)
        if not any(
            all(annotations.get(k) == v for k, v in filt.items())
            for filt in annotation_filters
        ):
            continue

        type = annotations.get("kaapana.ai/type")
        if not type:
            logger.error(
                f"Application ingress {ingress.metadata.name} in namespace {ingress.metadata.namespace} doesn't have `kaapana.ai/type` in annotations: {annotations}"
            )
            continue

        # Helm normally injects the release-name annotation. Fall back to the
        # ingress name so older or externally mutated resources stay visible.
        release_name = annotations.get("meta.helm.sh/release-name", ingress.metadata.name)
        # No need for error logging now that we have a fallback.


        created_at = ingress.metadata.creation_timestamp.isoformat()

        # extract paths and project
        paths = []
        project = ""
        if ingress.spec.rules:
            rule = ingress.spec.rules[0]
            if rule.http and rule.http.paths:
                for p in rule.http.paths:
                    paths.append(p.path)
                    extracted_project = _extract_project_name(p.path)
                    # confirm that the project is the same for all paths, raise error if not
                    if project != "" and extracted_project != project:
                        raise AttributeError(
                            f"Multiple projects found in paths: {paths}"
                        )
                    project = extracted_project

        res.append(
            schemas.ActiveApplication(
                name=ingress.metadata.name,
                namespace=ingress.metadata.namespace,
                created_at=created_at,
                project=project,
                paths=paths,
                annotations=annotations,
                release_name=release_name,
                from_workflow_run=type.lower() == "triggered",
                ready=False,
            )
        )

    return res
