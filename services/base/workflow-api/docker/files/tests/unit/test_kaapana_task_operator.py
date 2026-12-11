import importlib.util
import logging
import sys
import types
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("task_api.runners.RemoteRunner")
from task_api.processing_container.task_models import RemoteExecutionConfig, RemoteResources  # noqa: E402
from task_api.runners.RemoteRunner import RemoteRunner  # noqa: E402

OPERATOR_FILE = Path(__file__).parents[2] / "app" / "adapters" / "engine_utils" / "KaapanaTaskOperator.py"
REMOTE_CONFIG = RemoteExecutionConfig(backend_id="hpc", resources=RemoteResources(walltime_s=600))


class FakeBaseOperator:
    def __init__(self, task_id, *args, **kwargs):
        self.task_id = task_id
        self.log = logging.getLogger(task_id)

    def pre_execute(self, context):
        pass


def fake_airflow():
    class AirflowException(Exception):
        pass

    class AirflowSkipException(AirflowException):
        pass

    modules = {
        "airflow": types.ModuleType("airflow"),
        "airflow.exceptions": types.ModuleType("airflow.exceptions"),
        "airflow.models": types.ModuleType("airflow.models"),
        "airflow.operators": types.ModuleType("airflow.operators"),
        "airflow.operators.python": types.ModuleType("airflow.operators.python"),
        "airflow.utils": types.ModuleType("airflow.utils"),
        "airflow.utils.context": types.ModuleType("airflow.utils.context"),
    }
    modules["airflow.exceptions"].AirflowException = AirflowException
    modules["airflow.exceptions"].AirflowSkipException = AirflowSkipException
    modules["airflow.models"].BaseOperator = FakeBaseOperator
    modules["airflow.operators.python"].get_current_context = dict
    modules["airflow.utils.context"].Context = dict
    return modules


@pytest.fixture(scope="module")
def operator_module():
    with pytest.MonkeyPatch.context() as patch:
        for name, module in fake_airflow().items():
            patch.setitem(sys.modules, name, module)
        patch.setattr("kubernetes.config.load_config", lambda *args, **kwargs: None)
        patch.setenv("AIRFLOW_HOME", "/tmp/airflow")
        patch.setenv("PLATFORM_PREFIX", "kaapana")
        spec = importlib.util.spec_from_file_location("KaapanaTaskOperator", OPERATOR_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module


@pytest.fixture
def operator_class(operator_module):
    return operator_module.KaapanaTaskOperator


def make_operator(operator_class, **kwargs):
    return operator_class(task_id="register", image="registry.example/register:1", taskTemplate="register", **kwargs)


def make_context(operator, run_remote=None, try_number=1, map_index=-1):
    env = [] if run_remote is None else [{"name": "KAAPANA_RUN_REMOTE", "value": run_remote}]
    conf = {"task_form": {operator.task_id: {"env": env}}}
    return {
        "task": operator,
        "dag_run": SimpleNamespace(conf=conf, run_id="run-1", id=7),
        "ti": SimpleNamespace(
            dag_id="registration", task_id=operator.task_id, map_index=map_index, try_number=try_number
        ),
    }


@pytest.mark.parametrize("run_remote", [None, "false", False])
def test_step_with_remote_config_runs_as_pod_unless_switched_on(operator_module, operator_class, run_remote):
    operator = make_operator(operator_class, remote_config=REMOTE_CONFIG)
    assert operator_class.runner_for(make_context(operator, run_remote)) is operator_module.KubernetesRunner


@pytest.mark.parametrize("run_remote", ["true", "True", True])
def test_switch_sends_a_step_with_remote_config_to_the_backend(operator_class, run_remote):
    operator = make_operator(operator_class, remote_config=REMOTE_CONFIG)
    assert operator_class.runner_for(make_context(operator, run_remote)) is RemoteRunner


def test_switch_does_nothing_without_remote_config(operator_module, operator_class):
    operator = make_operator(operator_class)
    assert operator_class.runner_for(make_context(operator, "true")) is operator_module.KubernetesRunner


def test_pod_run_keeps_ninety_minutes(operator_class):
    operator = make_operator(operator_class, remote_config=REMOTE_CONFIG)
    operator.pre_execute(make_context(operator, "false"))
    assert operator.execution_timeout == timedelta(minutes=90)


def test_remote_run_gets_the_runners_longest_duration(operator_class):
    operator = make_operator(operator_class, remote_config=REMOTE_CONFIG)
    operator.pre_execute(make_context(operator, "true"))
    assert operator.execution_timeout == timedelta(seconds=RemoteRunner.max_duration_s(REMOTE_CONFIG))


def test_workflow_time_limit_wins_for_both(operator_class):
    for run_remote in ("false", "true"):
        operator = make_operator(operator_class, remote_config=REMOTE_CONFIG, execution_timeout=timedelta(hours=3))
        operator.pre_execute(make_context(operator, run_remote))
        assert operator.execution_timeout == timedelta(hours=3)


def test_idempotency_key_changes_with_each_attempt_and_map_index(operator_class):
    operator = make_operator(operator_class, remote_config=REMOTE_CONFIG)
    key = operator_class.remote_idempotency_key
    first = key(make_context(operator))
    assert key(make_context(operator)) == first
    assert key(make_context(operator, try_number=2)) != first
    assert key(make_context(operator, map_index=3)) != first
