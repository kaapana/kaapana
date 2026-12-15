"""Pins which nnU-Net commands start_nnunet.sh runs; its failures otherwise only show in a GPU pod."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).parents[1]
    / "data-processing/processing-pipelines/nnunet/processing-containers/nnunet"
    / "files/start_nnunet.sh"
)
COMMANDS = [
    "nnUNetv2_plan_and_preprocess",
    "nnUNetv2_train",
    "nnUNetv2_accumulate_crossval_results",
]
# Records its call; a training of the fold named in FAIL_FOLD fails.
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
[ "$(basename "$0") $3" != "nnUNetv2_train $FAIL_FOLD" ]
"""


@pytest.fixture
def run(tmp_path):
    for command in COMMANDS:
        stub = tmp_path / "bin" / command
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(STUB)
        stub.chmod(0o755)
    calls = tmp_path / "calls"

    def run(**env):
        env = {
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "WORKFLOW_DIR": "workflow",
            "OPERATOR_IN_DIR": "in",
            "OPERATOR_OUT_DIR": "out",
            "TASK_NUM": "7",
            "TASK_DESCRIPTION": "test",
            "PLAN_NETWORK_PLANNER": "nnUNetPlannerResEncM",
            "TRAIN_NETWORK_TRAINER": "nnUNetTrainer",
            # anything but "all" skips create_dataset.py
            "PREP_INCREMENT_STEP": "from_dataset_properties",
            "PREP_PREPROCESS": "True",
            "PREP_TL": "3",
            "PREP_TF": "2",
            **env,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)], env=env, capture_output=True, text=True
        )
        lines = calls.read_text().splitlines() if calls.exists() else []
        return result, [line.split() for line in lines]

    return run


@pytest.mark.parametrize(
    "model, processes", [("2d", "3"), ("3d_lowres", "3"), ("3d_fullres", "2")]
)
def test_preprocessing_gets_a_process_count_for_every_model(run, model, processes):
    result, calls = run(MODE="preprocess", MODEL=model)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls[0][calls[0].index("-np") + 1] == processes
