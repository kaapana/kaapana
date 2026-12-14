import base64
import json
import re
import secrets
import subprocess
from os.path import dirname, join
from typing import List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from kaapanapy.logger import get_logger

from . import file_handler, helm_helper, schemas, utils, validation
from .auth_utils import has_access_token, is_admin_request, may_complete_app, may_see_app, public_values
from .config import settings
from .ttl_cache import SingleValueTTLCache

# TODO: add endpoint for /helm-delete-file
# TODO: add dependency injection

router = APIRouter()
templates = Jinja2Templates(directory=join(dirname(str(__file__)), "templates"))

logger = get_logger(__name__)


async def _fetch_project(project_id: str) -> Optional[dict]:
    url = f"{settings.aii_service_url}/projects/{project_id}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(url)
        if response.status_code != 200:
            logger.warning(
                "Failed to fetch project from AII: status=%s",
                response.status_code,
            )
            return None
        payload = response.json()
        if not isinstance(payload, dict):
            return None
        return payload
    except Exception:
        logger.warning("Failed to fetch project %s from AII", project_id)
        return None


async def _fetch_project_whitelist(project_id: str) -> Optional[list[str]]:
    url = f"{settings.aii_service_url}/projects/{project_id}/multiinstallable-whitelist"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(url)
        if response.status_code != 200:
            logger.warning(
                "Failed to fetch project whitelist from AII: status=%s",
                response.status_code,
            )
            return None
        payload = response.json()
        if not isinstance(payload, list):
            return None
        return [str(app) for app in payload]
    except Exception:
        logger.warning("Failed to fetch project whitelist from AII for project %s", project_id)
        return None


def _reject_admin_only_fields(payload: dict, fields) -> None:
    present = [field for field in fields if field in payload]
    if present:
        raise HTTPException(status_code=403, detail=f"Only admins can set {', '.join(present)}.")


def _reject_undeclared_extension_params(payload: dict) -> None:
    # Each extension parameter becomes a global helm value, so other keys could change any platform setting.
    extension_params = payload.get("extension_params", {})
    if not isinstance(extension_params, dict):
        raise HTTPException(status_code=400, detail="extension_params must be an object.")
    values = helm_helper.helm_show_values(name=payload["name"], version=payload["version"])
    declared = (values or {}).get("extension_params") or {}
    undeclared = sorted(key for key in extension_params if key not in declared)
    if undeclared:
        raise HTTPException(
            status_code=403,
            detail=f"The chart does not declare these extension parameters: {', '.join(undeclared)}.",
        )


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@router.post("/filepond-upload")
async def post_filepond_upload(request: Request):
    try:
        form = await request.form()
        logger.info(f"POST filepond-upload called, req form {form}")
        patch = file_handler.filepond_init_upload(form)

    except Exception as e:
        logger.error(f"/file upload failed {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Filepond Upload Initialization failed")

    return Response(content=patch, status_code=200)


@router.patch("/filepond-upload")
async def patch_filepond_upload(request: Request, patch: str):
    logger.debug(f"PATCH filepond-upload called, {request=} {patch=}")
    ulength = request.headers.get("upload-length", None)
    uname = request.headers.get("upload-name", None)
    res, success = await file_handler.filepond_upload_stream(request, patch, ulength, uname)
    if success and res == "":
        return Response(patch, 200)
    elif success and res != "":
        return Response(f"{res} uploaded succesfully", 200)
    elif not success:
        return Response(f"Filepond upload failed: {res}", 500)
    else:
        return Response("Filepond upload failed: Internal Error", 500)


@router.head("/filepond-upload")
def head_filepond_upload(request: Request, patch: str):
    logger.info(f"HEAD filepond-upload called, {request=} {patch=}")
    ulength = request.headers.get("upload-length", None)
    try:
        offset = file_handler.filepond_get_offset(patch, ulength)
        return Response(str(offset), 200)
    except Exception as e:
        logger.error(e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"HEAD /filepond-upload failed {e}")


@router.delete("/filepond-upload")
async def delete_filepond_upload(request: Request):
    logger.info(f"DELETE filepond-upload called, {request=}")
    body = await request.body()
    patch = body.decode("utf-8")
    fname = file_handler.filepond_delete(patch)
    if fname != "":
        return Response(f"Deleted {fname} succesfully.", 200)
    else:
        return Response(
            "Only removing the file in frontend, the file in the target location was already successfully uploaded",
        )


@router.post("/file")
async def upload_file(file: UploadFile):
    logger.info(f"chart file {file.filename}")
    content = await file.read()
    platforms = False
    if file.filename.startswith("/platform/"):
        platforms = True
    res, msg = file_handler.add_file(file, content, platforms)
    if not res:
        logger.error(f"/file upload failed {msg}")
        return Response(f"File upload failed {msg}", 500)

    return Response(msg, 200)


@router.post("/file_chunks_init")
async def file_chunks_init(request: Request):
    try:
        payload = await request.json()
        logger.debug(f"in file_chunks_init, {payload=}")
        req_keys = ("name", "fileSize", "chunkSize", "index", "endIndex")
        if not all(k in payload.keys() for k in req_keys):
            raise AssertionError(f"All following keys are required: {req_keys}")
        platforms = False
        if "platforms" in payload:
            platforms = payload["platforms"]
        fpath, msg = file_handler.init_file_chunks(
            fname=payload["name"],
            fsize=payload["fileSize"],
            chunk_size=payload["chunkSize"],
            index=payload["index"],
            endindex=payload["endIndex"],
            platforms=platforms,
        )
        if not fpath:
            logger.error(msg)
            return Response(f"file upload init failed {msg}", 500)
        return Response(msg, 200)
    except Exception as e:
        logger.error(f"/file_chunks_init failed {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"File upload init failed {e}")


@router.post("/file_chunks")
async def upload_file_chunks(file: UploadFile):
    try:
        logger.debug(f"in upload_file_chunks {file.filename}, {file.content_type}")
        content = await file.read()
        next_index = file_handler.add_file_chunks(content)
        return Response(str(next_index), 200)
    except Exception as e:
        logger.error(f"/file_chunks failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="File upload failed")


# @router.websocket("/file_chunks/{client_id}")
# async def ws_upload_file_chunks(ws: WebSocket, client_id: int):
#     logger.info(f"in function upload_file_chunks with {client_id=}")
#     try:
#         await ws.accept()
#         file_info = await ws.receive_json()
#         logger.info(f"file info received in websocket: {file_info}")
#         fname = file_info["name"]
#         fsize = file_info["fileSize"]
#         chunk_size = file_info["chunkSize"]

#         fpath, msg = await file_handler.ws_add_file_chunks(ws, fname, fsize, chunk_size)

#         if fpath == "":
#             logger.error(msg)
#             return Response(msg, 500)

#     except WebSocketDisconnect:
#         logger.warning(f"WebSocket disconnected {client_id=}")
#     except Exception as e:
#         logger.error(f"upload file failed: {e}")


@router.get("/import-container")
async def import_container(filename: str, platforms: Optional[bool] = False):
    try:
        logger.info(f"/import-container called with {filename=}, {platforms=}")
        assert filename != "", "Required key 'filename' can not be empty"
        res, msg = await file_handler.run_containerd_import(filename, platforms=platforms)
        logger.debug(f"returned {res=}, {msg=}")
        if not res:
            logger.error(f"/import-container failed {msg}")
            return Response(f"Container import failed {msg}", 500)
        logger.info(f"Successfully imported {filename}")
        return Response(msg, 200)
    except (AssertionError, validation.InvalidValueError) as e:
        logger.error(f"/import-container failed: {e}", exc_info=True)
        raise HTTPException(400, f"Container import failed, bad request {str(e)}")
    except Exception as e:
        logger.error(f"/import-container failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Container import failed, bad request {str(e)}")


@router.get("/health-check")
async def health_check():
    return Response("Kube-Helm api is up and running!", 200)


@router.get("/update-extensions")
async def update_extensions():
    install_error, msg = utils.execute_update_extensions()
    if install_error is False:
        return Response(msg, 202)
    else:
        logger.error(f"/update-extensions failed {msg}")
        return Response(f"Extensions update failed {msg}", 500)


@router.post("/helm-delete-chart")
async def helm_delete_chart(request: Request):
    try:
        payload = await request.json()
        logger.info(f"/helm-delete-chart called with {payload=}")
        assert "release_name" in payload, "Required key 'release_name' not found in payload"
        release_version = None
        helm_command_addons = []
        helm_namespace = settings.helm_namespace
        multiinstallable = False
        platforms = False
        if "release_version" in payload:
            release_version = payload["release_version"]
        if "helm_command_addons" in payload:
            helm_command_addons = validation.check_delete_addons(payload["helm_command_addons"])
        if "helm_namespace" in payload:
            helm_namespace = payload["helm_namespace"]
        if ("multiinstallable" in payload) and payload["multiinstallable"].lower() in [
            "true",
            "yes",
        ]:
            multiinstallable = True
        if "platforms" in payload:
            platforms = payload["platforms"]

        project_header = request.headers.get("Project")
        if project_header and not is_admin_request(request):
            # Project members may only remove whitelisted applications from the namespace that kube-helm manages.
            _reject_admin_only_fields(payload, ("helm_namespace", "platforms"))
            try:
                project_form = json.loads(project_header)
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid Project header")
            project_id = project_form.get("id")
            if not project_id:
                raise HTTPException(status_code=400, detail="Invalid Project header")
            whitelist = await _fetch_project_whitelist(project_id)
            if whitelist is None:
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify application whitelist. Please try again later.",
                )
            release = payload["release_name"]
            is_whitelisted = any(release == e or release.startswith(e + "-") for e in whitelist)
            if whitelist and not is_whitelisted:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"'{release}' is not whitelisted for this project. "
                        f"Only admins can uninstall non-whitelisted applications."
                    ),
                )
        success, stdout = utils.helm_delete(
            release_name=payload["release_name"],
            release_version=release_version,
            helm_namespace=helm_namespace,
            helm_command_addons=helm_command_addons,
            multiinstallable=multiinstallable,
            platforms=platforms,
        )
        if success:
            return Response(f"Started uninstalling {payload['release_name']}", 200)
        else:
            return Response(f"Chart uninstall command failed{stdout}", 400)
    except (AssertionError, validation.InvalidValueError) as e:
        logger.error(f"/helm-delete-chart failed: {str(e)}", exc_info=True)
        return Response(f"Chart uninstall failed, bad request {str(e)}", 400)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"/helm-delete-chart failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Chart uninstall failed {str(e)}")


@router.post("/delete-namespace")
async def delete_namespace(request: Request):
    try:
        payload = await request.json()
        logger.info(f"/delete-namespace called with {payload=}")
        assert "namespace" in payload, "Required key 'namespace' not found in payload"
        return Response(utils.delete_namespace(payload["namespace"]), 200)
    except (AssertionError, utils.NamespaceDeleteRefused) as e:
        logger.error(f"/delete-namespace failed: {e}")
        return Response(f"Namespace delete failed, bad request {e}", 400)
    except utils.NamespaceDeleteForbidden as e:
        logger.error(f"/delete-namespace failed: {e}")
        return Response(str(e), 403)
    except Exception as e:
        logger.error(f"/delete-namespace failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Namespace delete failed {e}")


@router.post("/helm-install-chart")
async def helm_install_chart(request: Request):
    try:
        payload = await request.json()
        logger.debug(f"/helm-install-chart called with {payload=}")
        assert "name" in payload, "Required key 'name' not found in payload"
        assert "version" in payload, "Required key 'version' not found in payload"
        project_header = request.headers.get("Project")
        # Project members may launch whitelisted applications. The server decides how and where they run.
        project_member_request = bool(project_header) and not is_admin_request(request)
        if project_member_request:
            _reject_admin_only_fields(payload, ("release_name", "sets", "platforms"))
        platforms = False
        cmd_addons = []
        blocking = False
        if ("platforms" in payload) and (str(payload["platforms"]).lower() == "true"):
            platforms = True
            cmd_addons = ["--create-namespace"]
        if ("blocking" in payload) and (str(payload["blocking"]).lower() == "true"):
            blocking = True
        # The keywords control the whitelist check and the release labels, so only the chart may set them.
        chart = helm_helper.helm_show_chart(name=payload["name"], version=payload["version"], platforms=platforms)
        keywords = chart.get("keywords", [])
        payload["keywords"] = keywords
        if project_member_request and "kaapanamultiinstallable" not in keywords:
            raise HTTPException(
                status_code=403,
                detail=f"'{payload['name']}' is not a multi-installable application. Only admins can install it.",
            )
        if project_member_request:
            _reject_undeclared_extension_params(payload)

        if "kaapanamultiinstallable" in keywords:
            if project_header:
                try:
                    project_form = json.loads(project_header)
                except json.JSONDecodeError:
                    raise HTTPException(status_code=400, detail="Invalid Project header")
                project_id = project_form.get("id")
                if project_member_request:
                    if not project_id:
                        raise HTTPException(status_code=400, detail="Invalid Project header")
                    app_name = payload["name"]
                    project_whitelist = await _fetch_project_whitelist(project_id)
                    if project_whitelist is None:
                        raise HTTPException(
                            status_code=503,
                            detail="Could not verify application whitelist. Please try again later.",
                        )
                    if project_whitelist and app_name not in project_whitelist:
                        raise HTTPException(
                            status_code=403,
                            detail=(
                                f"'{app_name}' is not whitelisted for this project. "
                                f"You do not have permission to launch it. "
                                f"Contact your project admin to add it to the whitelist."
                            ),
                        )

                # The Project header from the frontend only carries {name, id};
                # resolve the full project from AII to get the derived fields
                # (short_id for the MinIO bucket, kubernetes_namespace).
                project = await _fetch_project(project_id) if project_id else None
                if project is None:
                    raise HTTPException(
                        status_code=503,
                        detail="Could not resolve the project. Please try again later.",
                    )
                payload["extension_params"] = payload.get("extension_params", {})
                payload["extension_params"]["project_id"] = project.get("id")
                payload["extension_params"]["project_name"] = project.get("name")
                payload["extension_params"]["project_short_id"] = project.get("short_id")
                payload["extension_params"]["project_namespace"] = project.get("kubernetes_namespace")

        should_install, message, keywords, release_name, cmd = utils.helm_install(
            payload,
            blocking=blocking,
            platforms=platforms,
            helm_command_addons=cmd_addons,
            execute_cmd=False,
        )
        if not should_install:
            return Response(message, 200)
        success, stdout = await utils.helm_install_cmd_run_async(release_name, payload["version"], cmd, keywords)
        logger.debug(f"await ended {success=} {stdout=}")
        if success:
            return Response(f"Successfully installed: {release_name}", 200)
        else:
            return Response(f"Chart install command failed for {release_name}", 500)
    except (AssertionError, validation.InvalidValueError) as e:
        logger.error(f"/helm-install-chart failed: {str(e)}", exc_info=True)
        return Response(f"Chart install failed, bad request {str(e)}", 400)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"/helm-install-chart failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Chart install failed {str(e)}")


@router.post("/pull-docker-image")
async def pull_docker_image(request: Request):
    """
    Runs helm install command in the background
    """
    try:
        payload = await request.json()
        logger.info(f"/pull-docker-image called {payload=}")
        release_name = f"pull-docker-chart-{secrets.token_hex(10)}"
        utils.pull_docker_image(
            release_name,
            docker_image=payload["docker_image"],
            docker_version=payload["docker_version"],
            docker_registry_url=payload["docker_registry_url"],
        )
        return Response(
            f"Trying to download the docker container {payload['docker_registry_url']}/{payload['docker_image']}:{payload['docker_version']}",
            202,
        )
    except subprocess.CalledProcessError as e:
        utils.helm_delete(release_name)
        logger.error(e, exc_info=True)
        return Response(
            f"Unable to download container {payload['docker_registry_url']}/{payload['docker_image']}:{payload['docker_version']}",
            500,
        )
    except Exception as e:
        logger.error(f"/pull-docker-image failed: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail=f"Pulling docker image failed {e}")


@router.post("/complete-active-application")
async def complete_active_application(request: Request):
    try:
        payload = await request.json()
        logger.info(f"/complete-active-application called with {payload=}")

        release_name = payload.get("release_name")
        if not release_name:
            return Response("Payload does not have mandatory key: 'release_name'", status_code=400)
        if not validation.is_release_name(release_name):
            return Response("Payload contains an invalid 'release_name'", status_code=400)
        if has_access_token(request) and not is_admin_request(request):
            workflow_apps = [
                app
                for app in utils.get_active_apps_from_ingresses([{"kaapana.ai/type": "triggered"}])
                if app["release_name"] == release_name
            ]
            if not workflow_apps or not all(may_complete_app(request, app) for app in workflow_apps):
                return Response(
                    f"Not allowed to complete active application: {release_name}",
                    status_code=403,
                )
        # check if the deployed release contains label: kaapanaint
        # helm reads the filter as an unanchored regular expression, which also matches longer release names.
        releases = utils.helm_ls(
            release_filter=f"^{re.escape(release_name)}$",
            label_filter="kaapana.ai/kaapanaint=True",
        )
        if not any(release.get("name") == release_name for release in releases):
            logger.error(f"No deployed releases found with name: {release_name} and label: kaapana.ai/kaapanaint=True")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to complete active application: release {release_name} does not have correct annotations",
            )

        # delete chart
        success, stdout = utils.helm_delete(release_name=release_name)
        if success:
            logger.info(f"Successfully completed active application {release_name}")
            return Response(f"Completed active application: {release_name}", status_code=200)
        else:
            logger.error(f"Helm chart deletion failed for {release_name}: {stdout}")
            return Response(f"Failed to complete active application: {stdout}", status_code=500)

    except Exception as e:
        logger.error(f"/complete-active-application failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.get("/active-applications", response_model=List[schemas.ActiveApplication])
async def get_active_applications(
    request: Request,
) -> List[schemas.ActiveApplication]:
    """
    Returns a list of all active applications (i.e. applications that have an ingress) that match the annotation filter:
        `'kaapana.ai/type' == 'application'` OR `'kaapana.ai/type' == 'triggered'`
    Admins and in-cluster callers without a token get every app; other users only
    the apps of the projects in their token's `projects` claim.
    `values` holds only the app's `extension_params`.
    """
    try:
        ingress_annotation_filters = [
            {"kaapana.ai/type": "application"},
            {"kaapana.ai/type": "triggered"},
        ]
        # get all ingress objects
        active_apps = [
            app
            for app in utils.get_active_apps_from_ingresses(ingress_annotation_filters)
            if may_see_app(request, app["project"])
        ]
        logger.info(f"Found {active_apps=} ingresses with filter {ingress_annotation_filters}")
        if not active_apps:
            logger.warning(f"No application ingresses found with filter {ingress_annotation_filters}")
            return []

        # add "ready" status to the found ingress objects
        for active_app in active_apps:
            # get the release name of the chart from ingress
            release_name = active_app["release_name"]
            # get all k8s objects of the chart, the ready status and per-pod info
            _, ready, _, kube_info = helm_helper.get_kube_objects(release_name)
            # find the deployed chart inside the extension object
            active_app["ready"] = ready
            # surface per-pod status so the frontend can tell initializing apart from errors
            active_app["pods"] = [
                {"name": n, "ready": r, "status": s, "restarts": rs, "age": a}
                for n, r, s, rs, a in zip(
                    kube_info.name,
                    kube_info.ready,
                    kube_info.status,
                    kube_info.restarts,
                    kube_info.age,
                )
            ]

            try:
                # every release carries the platform's global values, secrets included
                values = public_values(helm_helper.helm_get_values(release_name))
                if values:
                    active_app["values"] = values
            except Exception as values_error:
                logger.warning(f"Could not fetch helm values for {release_name}: {values_error}")

        return active_apps
    except Exception as e:
        logger.error(f"/active-applications failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Getting active applications failed: {str(e)}")


# The expensive part (listing ingresses cluster-wide) is project-independent,
# so cache the parsed listing once and filter per request; TTL matches
# portal-api's menu cache. Cached entries are shared across requests — callers
# must only READ them (/active-applications mutates its results in place).
_triggered_apps_cache = SingleValueTTLCache(ttl_seconds=10)


@router.get("/pending-applications-count")
async def get_pending_applications_count(request: Request) -> dict[str, int]:
    """Number of workflow-triggered applications awaiting input in the requesting project.

    Backs the generic ui.badge-path menu badge on the "Tasks" entry. The project
    comes from the gateway-injected `Project` header (the resolved AII project),
    the same mechanism the frontend's project-scoped calls rely on. The count
    mirrors the Tasks view's filter (from_workflow_run + project id match), so a
    request carrying no usable project (no header, or a header with no `id`)
    yields 0. The triggered-ingress listing comes from the shared 10s TTL cache
    above; only the per-project filter runs per request.
    """
    try:
        project_header = request.headers.get("Project")
        if not project_header:
            return {"count": 0}
        try:
            project_id = json.loads(project_header).get("id")
        except (json.JSONDecodeError, AttributeError):
            raise HTTPException(status_code=400, detail="Invalid Project header")
        # An empty id must not be compared: utils._extract_project_name returns
        # "" for every triggered ingress whose path does not parse, so `{"id":""}`
        # would match that catch-all bucket and count foreign applications.
        if not project_id:
            return {"count": 0}
        triggered = await _triggered_apps_cache.get_async(
            lambda: utils.get_active_apps_from_ingresses([{"kaapana.ai/type": "triggered"}])
        )
        count = sum(1 for app in triggered if str(app["project"]) == str(project_id))
        return {"count": count}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"/pending-applications-count failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Getting pending applications count failed: {str(e)}",
        )


@router.get("/extensions")
async def extensions():
    # TODO: return Response with status code, fix front end accordingly
    try:
        cached_extensions = helm_helper.get_extensions_list()

        return cached_extensions

    except Exception:
        logger.error("/extensions FAILED", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get extensions")


@router.get("/platforms")
async def get_platforms():
    try:
        platforms = helm_helper.get_extensions_list(platforms=True)

        return platforms

    except Exception as e:
        logger.error(f"/platforms FAILED {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get platforms")


@router.get("/available-platforms")
async def available_platforms(
    container_registry_url: Optional[str] = None,
    encoded_auth: Optional[str] = None,
    platform_name: str = "kaapana-admin-chart",
    auth_url: Optional[str] = None,
) -> List[str]:
    if container_registry_url is None and encoded_auth is None:
        if auth_url is not None:
            raise HTTPException(
                status_code=400,
                detail="auth_url can only be given together with container_registry_url and encoded_auth.",
            )
        try:
            release_values = helm_helper.helm_get_values(
                settings.release_name, helm_namespace="default", raise_on_error=True
            )
        except RuntimeError:
            logger.error("Could not read the platform's registry settings", exc_info=True)
            raise HTTPException(status_code=500, detail="Could not read this platform's registry settings.")
        global_values = (release_values or {}).get("global") or {}
        container_registry_url = global_values.get("registry_url") or ""
        if not container_registry_url:
            raise HTTPException(
                status_code=404,
                detail="This platform has no registry configured yet. Enter one manually.",
            )
        username = global_values.get("credentials_registry_username") or ""
        password = global_values.get("credentials_registry_password") or ""
        encoded_auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    elif container_registry_url is None or encoded_auth is None:
        raise HTTPException(status_code=400, detail="container_registry_url and encoded_auth must be given together.")

    try:
        decoded = base64.b64decode(encoded_auth).decode()
        container_registry_username, container_registry_password = decoded.split(":", 1)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid encoded_auth format")

    try:
        # Extract host and path
        registry_parts = container_registry_url.split("/")
        registry_host = registry_parts[0]
        registry_path = "/".join(registry_parts[1:])

        scope = f"repository:{registry_path}/{platform_name}:pull"
        logger.info(f"Using scope: {scope}")

        async with httpx.AsyncClient() as client:
            service = "container_registry"
            if auth_url is None:
                challenge = (await client.get(f"https://{registry_host}/v2/", timeout=10.0)).headers.get(
                    "www-authenticate", ""
                )
                fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
                if "realm" not in fields:
                    raise HTTPException(
                        status_code=502,
                        detail=f"{registry_host} did not name a token service. Enter the token service URL.",
                    )
                auth_url = fields["realm"]
                service = fields.get("service", service)

            params = {
                "client_id": "docker",
                "offline_token": "true",
                "service": service,
                "scope": scope,
            }
            logger.info(f"Fetching token from: {auth_url} with params: {params}")
            credentials = (
                (container_registry_username, container_registry_password)
                if container_registry_username or container_registry_password
                else None
            )
            token_response = await client.get(auth_url, params=params, auth=credentials, timeout=10.0)
            token_response.raise_for_status()
            token = token_response.json().get("token")

            if not token:
                raise HTTPException(status_code=401, detail="Authentication failed, token not received")

            # Get tags
            headers = {
                "Accept": "application/vnd.docker.distribution.manifest.v2+json",
                "Authorization": f"Bearer {token}",
            }
            tags_url = f"https://{registry_host}/v2/{registry_path}/{platform_name}/tags/list"
            logger.info(f"Fetching tags from: {tags_url}")

            tags_response = await client.get(tags_url, headers=headers)
            tags_response.raise_for_status()
            tags_json = tags_response.json()
            logger.info(f"Tags response: {tags_json}")
            tags = tags_json.get("tags", [])

        return sorted(tags, reverse=True)

    except HTTPException:
        raise
    except httpx.TimeoutException:
        logger.error("Request timed out")
        raise HTTPException(
            status_code=504,
            detail="Gateway Timeout: The request to the container registry timed out.",
        )
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error: {e.response.status_code} - {e.response.text}")
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception as e:
        logger.exception("Unexpected error occurred")
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.get("/view-chart-status")
async def view_chart_status(release_name: str):
    status = utils.helm_status(release_name)
    if status:
        return status
    else:
        return Response("Release not found", 404)
