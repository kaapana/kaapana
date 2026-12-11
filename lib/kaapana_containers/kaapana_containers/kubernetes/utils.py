import io
import logging
import re
import tarfile
import time
import uuid
from contextlib import contextmanager
from typing import Generator, Optional

from kubernetes import client, config
from kubernetes.stream import stream
from pydantic import BaseModel

RESOLVE_IMAGE_TIMEOUT_S = 300
PULL_FAILURES = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"}
WORKDIR_PATTERN = re.compile(r"^/[A-Za-z0-9._/-]*$")


class ImageResolutionError(Exception):
    pass


class ResolvedImage(BaseModel):
    image: str
    workdir: Optional[str] = None


class KubernetsUtils:
    logger = logging.getLogger(__name__)

    @classmethod
    @contextmanager
    def extract_file_from_image(
        cls,
        image: str,
        file_path: str,
        namespace: str = "default",
        registry_secret: str | None = None,
    ) -> Generator[io.BytesIO, None, None]:
        config.load_config()

        core = client.CoreV1Api()
        name = f"extract-file-{uuid.uuid4().hex[:8]}"

        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name=name),
            spec=client.V1PodSpec(
                restart_policy="Never",
                containers=[
                    client.V1Container(
                        name=name,
                        image=image,
                        command=["sleep", "3600"],
                    )
                ],
                image_pull_secrets=([client.V1LocalObjectReference(name=registry_secret)] if registry_secret else None),
            ),
        )

        try:
            core.create_namespaced_pod(namespace=namespace, body=pod)
            KubernetsUtils._wait_for_pod_ready(core, name, namespace)
            cls.logger.info(f"Pod {name} is ready")

            exec_command = [
                "tar",
                "cf",
                "-",
                "-C",
                "/",  # Start from root
                file_path.lstrip("/"),
            ]

            # The tar stream is binary. In text mode, the kubernetes client decodes each frame on its own.
            # This replaces bytes that are not valid UTF-8 and corrupts the stream.
            tar_bytes = stream(
                core.connect_get_namespaced_pod_exec,
                name=name,
                namespace=namespace,
                command=exec_command,
                container=name,
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _preload_content=False,
                binary=True,
            )

            file_stream = io.BytesIO()
            while tar_bytes.is_open():
                tar_bytes.update(timeout=1)
                if tar_bytes.peek_stdout():
                    file_stream.write(tar_bytes.read_stdout())
                if tar_bytes.peek_stderr():
                    err = tar_bytes.read_stderr()
                    cls.logger.info(f"[stderr]: {err.decode('utf-8', 'replace')}")
            tar_bytes.close()
            file_stream.seek(0)

            with tarfile.open(fileobj=file_stream, mode="r:") as tar:
                member = tar.getmembers()[0]
                extracted = tar.extractfile(member)
                if extracted:
                    yield io.BytesIO(extracted.read())
                else:
                    raise Exception("Failed to extract file from tar")
        finally:
            try:
                core.delete_namespaced_pod(name=name, namespace=namespace, body=client.V1DeleteOptions())
            except Exception as e:
                cls.logger.warning(f"Failed to delete pod {name}: {e}")

    @staticmethod
    def _wait_for_pod_ready(core_api: client.CoreV1Api, pod_name: str, namespace: str, timeout: int = 60):
        start = time.time()
        while True:
            pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
            phase = pod.status.phase
            if phase in ["Running", "Succeeded"]:
                return
            if phase == "Failed":
                raise Exception("Pod failed to start.")
            if time.time() - start > timeout:
                raise TimeoutError("Pod did not become ready in time.")
            time.sleep(1)

    @classmethod
    def resolve_image(
        cls,
        image: str,
        namespace: str = "default",
        registry_secret: str | None = "registry-secret",
        timeout_s: int = RESOLVE_IMAGE_TIMEOUT_S,
    ) -> ResolvedImage:
        """
        Pin image to the digest in the registry, as <repository>@sha256:<hex>, and find its working directory.

        Starts a short-lived pod that always pulls, so the digest is the registry's and not that of an older
        image cached under the same tag, and prints pwd, which is the image's WORKDIR. Runtimes that ignore
        WORKDIR, like Apptainer, need it explicitly. workdir is None if the image can't run pwd.

        :raises ImageResolutionError: If the image can't be pulled, is only a local image or isn't resolved in time.
        """
        config.load_config()
        core = client.CoreV1Api()
        name = f"resolve-digest-{uuid.uuid4().hex[:8]}"
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name=name, labels={"kaapana.ai/type": "resolve-image-digest"}),
            spec=client.V1PodSpec(
                restart_policy="Never",
                automount_service_account_token=False,
                containers=[
                    client.V1Container(
                        name="main",
                        image=image,
                        image_pull_policy="Always",
                        command=["pwd"],
                        resources=client.V1ResourceRequirements(
                            requests={"cpu": "10m", "memory": "16Mi"}, limits={"cpu": "100m", "memory": "64Mi"}
                        ),
                        security_context=client.V1SecurityContext(
                            allow_privilege_escalation=False, capabilities=client.V1Capabilities(drop=["ALL"])
                        ),
                    )
                ],
                image_pull_secrets=([client.V1LocalObjectReference(name=registry_secret)] if registry_secret else None),
            ),
        )
        core.create_namespaced_pod(namespace=namespace, body=pod)
        try:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                status = core.read_namespaced_pod(name=name, namespace=namespace).status
                for container in status.container_statuses or []:
                    state = container.state
                    waiting = state.waiting if state else None
                    if waiting and waiting.reason in PULL_FAILURES:
                        raise ImageResolutionError(f"Could not pull {image}: {waiting.reason}: {waiting.message}")
                    image_id = container.image_id or ""
                    if image_id.startswith("sha256:"):
                        raise ImageResolutionError(
                            f"{image} resolved to a local image ID only ({image_id}); remote execution needs an "
                            "image pulled from a registry"
                        )
                    terminated = state.terminated if state else None
                    if "@sha256:" in image_id and terminated is not None:
                        return ResolvedImage(
                            image=cls._pinned(image, image_id),
                            workdir=cls._workdir(core, name, namespace) if terminated.exit_code == 0 else None,
                        )
                time.sleep(2)
            raise ImageResolutionError(f"Could not resolve the digest of {image} within {timeout_s} s")
        finally:
            try:
                core.delete_namespaced_pod(name=name, namespace=namespace, body=client.V1DeleteOptions())
            except client.ApiException as e:
                cls.logger.warning(f"Failed to delete pod {name}: {e}")

    @staticmethod
    def _pinned(image: str, image_id: str) -> str:
        if "@sha256:" in image:
            return image
        repository = image.rsplit(":", 1)[0] if image.rfind(":") > image.rfind("/") else image
        return f"{repository}@{image_id.split('@', 1)[1]}"

    @classmethod
    def _workdir(cls, core: client.CoreV1Api, name: str, namespace: str) -> Optional[str]:
        try:
            output = core.read_namespaced_pod_log(name=name, namespace=namespace, container="main").strip()
        except client.ApiException as e:
            cls.logger.warning(f"Could not read the working directory from pod {name}: {e}")
            return None
        if not WORKDIR_PATTERN.match(output) or ".." in output.split("/"):
            cls.logger.warning(f"Ignoring the working directory {output!r} of pod {name}: not a plain path")
            return None
        return output
