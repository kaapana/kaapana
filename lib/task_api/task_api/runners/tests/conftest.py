import pytest
from task_api.runners.RemoteRunner import RemoteRunner

from .fake_gateway import TOKEN, FakeGateway


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def runner(monkeypatch, tmp_path, gateway):
    token_file = tmp_path / "fake.token"
    token_file.write_text(TOKEN + "\n")
    backends = tmp_path / "backends.yaml"
    backends.write_text(
        f"backends:\n  fake:\n    url: http://gateway.test\n    token_file: {token_file}\n    allow_insecure_http: true\n"
    )
    monkeypatch.setattr(RemoteRunner, "backends_file", backends)
    monkeypatch.setattr(RemoteRunner, "transport", gateway.transport)
    monkeypatch.setattr(RemoteRunner, "poll_interval_s", 0)
    return RemoteRunner
