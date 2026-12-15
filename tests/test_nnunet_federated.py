"""Pins that federated training refuses cross-validation, which its aggregation would silently mix up."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPT = (
    Path(__file__).parents[1]
    / "data-processing/processing-pipelines/nnunet-federated/processing-containers"
    / "nnunet-federated/files/run_nnunet_federated.py"
)


@pytest.fixture
def training(monkeypatch):
    """Starts the federated training with the given workflow form; returns the form sent to the sites."""
    form = {}

    class Base:
        def __init__(self, workflow_dir=None):
            self.remote_conf_data = {
                "workflow_form": form,
                "federated_form": {
                    "federated_total_rounds": 2,
                    "global_fingerprint": "estimate",
                },
                "instance_names": ["a", "b"],
            }

    # containers-only packages
    for name in ["torch", "torch.utils", "torch.utils.tensorboard", "psutil", "numpy"]:
        monkeypatch.setitem(sys.modules, name, MagicMock())
    base = MagicMock(KaapanaFederatedTrainingBase=Base, timeit=lambda f: f)
    monkeypatch.setitem(sys.modules, "kaapana_federated", MagicMock())
    monkeypatch.setitem(sys.modules, "kaapana_federated.KaapanaFederatedTraining", base)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("run_nnunet_federated", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def start(**workflow_form):
        form.update(train_max_epochs=4, **workflow_form)
        return module.nnUNetFederatedTraining().remote_conf_data["workflow_form"]

    return start


def test_cross_validation_is_refused(training):
    with pytest.raises(ValueError, match="cross-validation"):
        training(train_fold="0,1,2,3,4")


@pytest.mark.parametrize("form", [{}, {"train_fold": "all"}])
def test_all_data_starts(training, form):
    assert training(**form)["epochs_per_round"] == 2
