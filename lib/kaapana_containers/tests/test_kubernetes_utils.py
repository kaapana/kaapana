import io
import logging
import socket
import tarfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from kaapana_containers.kubernetes.utils import ImageResolutionError, KubernetsUtils
from kubernetes import client
from kubernetes.stream.ws_client import STDERR_CHANNEL, STDOUT_CHANNEL
from websocket import ABNF

FILE_PATH = "/processing-container.json"
# The tar header of the single member takes the first 512 bytes of the stream.
TAR_HEADER_SIZE = 512


class _FakeWebsocket:
    """Replays exec frames to the real WSClient of the kubernetes client."""

    def __init__(self, frames: list[tuple[int, bytes]]):
        self._frames = list(frames)
        # WSClient polls the socket before it reads a frame, so the socket must stay readable.
        self._reader, self._writer = socket.socketpair()
        self._writer.send(b"x")
        self.sock = self._reader
        self.connected = True
        self.subprotocol = "v4.channel.k8s.io"

    def recv_data_frame(self, control_frame: bool):
        if not self._frames:
            self.connected = False
            return ABNF.OPCODE_CLOSE, SimpleNamespace(data=b"")
        channel, data = self._frames.pop(0)
        return ABNF.OPCODE_BINARY, SimpleNamespace(data=bytes([channel]) + data)

    def close(self, **kwargs):
        self.connected = False
        self._reader.close()
        self._writer.close()


def _tar_of(content: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo(FILE_PATH.lstrip("/"))
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _stdout_frames(data: bytes, frame_size: int) -> list[tuple[int, bytes]]:
    return [(STDOUT_CHANNEL, data[i : i + frame_size]) for i in range(0, len(data), frame_size)]


@pytest.fixture
def exec_frames():
    """Serve the frames that a test adds to the yielded list as the exec output of the helper pod."""
    frames = []
    running_pod = SimpleNamespace(status=SimpleNamespace(phase="Running"))
    with (
        patch("kaapana_containers.kubernetes.utils.config.load_config"),
        patch.object(client.CoreV1Api, "create_namespaced_pod"),
        patch.object(client.CoreV1Api, "read_namespaced_pod", return_value=running_pod),
        patch.object(client.CoreV1Api, "delete_namespaced_pod"),
        patch(
            "kubernetes.stream.ws_client.create_websocket",
            side_effect=lambda *args, **kwargs: _FakeWebsocket(frames),
        ),
    ):
        yield frames


def _extract() -> bytes:
    with KubernetsUtils.extract_file_from_image("registry.example.com/image:tag", FILE_PATH) as f:
        return f.read()


class TestExtractFileFromImage:
    def test_keeps_multibyte_character_across_frames(self, exec_frames):
        content = '{"description": "Größe"}\n'.encode()
        boundary = TAR_HEADER_SIZE + content.index("ö".encode()) + 1
        exec_frames.extend(_stdout_frames(_tar_of(content), boundary))

        assert _extract() == content

    def test_keeps_bytes_that_are_not_utf8(self, exec_frames):
        content = bytes(range(256))
        exec_frames.extend(_stdout_frames(_tar_of(content), 10240))

        assert _extract() == content

    def test_logs_stderr_as_text(self, exec_frames, caplog):
        content = b"{}\n"
        exec_frames.append((STDERR_CHANNEL, b"tar: warning\n"))
        exec_frames.extend(_stdout_frames(_tar_of(content), 10240))

        with caplog.at_level(logging.INFO, logger="kaapana_containers.kubernetes.utils"):
            assert _extract() == content

        assert "[stderr]: tar: warning" in caplog.text


DIGEST = "sha256:" + "d" * 64
REGISTRY_IMAGE = "registry.example:5000/kaapana/remote-hello"


class _FakePods:
    def __init__(self, image_id: str):
        self.image_id = image_id
        self.waiting = None
        self.exit_code = 0
        self.log = "/kaapana/app\n"
        self.running_reads = 0
        self.created, self.deleted, self.bodies = [], [], []

    def create_namespaced_pod(self, namespace, body):
        self.created.append(body.metadata.name)
        self.bodies.append(body)

    def read_namespaced_pod(self, name, namespace):
        terminated = None
        if self.waiting is None and self.running_reads == 0:
            terminated = SimpleNamespace(exit_code=self.exit_code)
        self.running_reads = max(0, self.running_reads - 1)
        state = SimpleNamespace(waiting=self.waiting, terminated=terminated)
        status = SimpleNamespace(container_statuses=[SimpleNamespace(image_id=self.image_id, state=state)])
        return SimpleNamespace(status=status)

    def read_namespaced_pod_log(self, name, namespace, container):
        if isinstance(self.log, Exception):
            raise self.log
        return self.log

    def delete_namespaced_pod(self, name, namespace, body):
        self.deleted.append(name)


@pytest.fixture
def fake_pods(monkeypatch):
    pods = _FakePods(f"{REGISTRY_IMAGE}@{DIGEST}")
    monkeypatch.setattr("kaapana_containers.kubernetes.utils.config.load_config", lambda: None)
    monkeypatch.setattr("kaapana_containers.kubernetes.utils.client.CoreV1Api", lambda: pods)
    monkeypatch.setattr("kaapana_containers.kubernetes.utils.time.sleep", lambda seconds: None)
    return pods


class TestResolveImage:
    @pytest.mark.parametrize("image", [f"{REGISTRY_IMAGE}:0.7.0", REGISTRY_IMAGE])
    def test_pins_the_image_to_the_pulled_digest(self, fake_pods, image):
        assert KubernetsUtils.resolve_image(image, "project-ns").image == f"{REGISTRY_IMAGE}@{DIGEST}"
        assert fake_pods.deleted == fake_pods.created

    def test_pulls_from_the_registry_and_reads_the_workdir(self, fake_pods):
        resolved = KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}:0.7.0", "project-ns")
        assert resolved.workdir == "/kaapana/app"
        [container] = fake_pods.bodies[0].spec.containers
        assert container.image_pull_policy == "Always"
        assert container.command == ["pwd"]
        assert fake_pods.bodies[0].spec.automount_service_account_token is False
        assert fake_pods.deleted == fake_pods.created

    def test_waits_until_pwd_has_run(self, fake_pods):
        fake_pods.running_reads = 3
        assert KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}:0.7.0", "project-ns").workdir == "/kaapana/app"
        assert fake_pods.running_reads == 0

    def test_keeps_a_pinned_image_and_still_finds_its_workdir(self, fake_pods):
        resolved = KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}@{DIGEST}", "project-ns")
        assert resolved.image == f"{REGISTRY_IMAGE}@{DIGEST}" and resolved.workdir == "/kaapana/app"

    @pytest.mark.parametrize("exit_code, log", [(127, ""), (0, "/kaapana app\n"), (0, "/a\n/b\n"), (0, "relative\n")])
    def test_leaves_out_an_unusable_workdir(self, fake_pods, exit_code, log):
        fake_pods.exit_code, fake_pods.log = exit_code, log
        resolved = KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}:0.7.0", "project-ns")
        assert resolved.image.endswith(DIGEST) and resolved.workdir is None

    def test_leaves_out_the_workdir_if_the_pod_log_is_unreadable(self, fake_pods):
        fake_pods.log = client.ApiException(status=403)
        assert KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}:0.7.0", "project-ns").workdir is None

    def test_rejects_a_local_only_image(self, fake_pods):
        fake_pods.image_id = "sha256:" + "e" * 64
        with pytest.raises(ImageResolutionError, match="local image ID"):
            KubernetsUtils.resolve_image("local-only/remote-hello:latest", "project-ns")
        assert fake_pods.deleted == fake_pods.created

    def test_reports_a_pull_failure_right_away(self, fake_pods):
        fake_pods.image_id = ""
        fake_pods.waiting = SimpleNamespace(reason="ErrImagePull", message="unauthorized: authentication required")
        with pytest.raises(ImageResolutionError, match="ErrImagePull: unauthorized"):
            KubernetsUtils.resolve_image(f"{REGISTRY_IMAGE}:0.7.0", "project-ns")
        assert fake_pods.deleted == fake_pods.created
