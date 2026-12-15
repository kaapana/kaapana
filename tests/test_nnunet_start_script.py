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


def trained_folds(calls):
    return [call[3] for call in calls if call[0] == "nnUNetv2_train"]


@pytest.mark.parametrize("fold", ["all", "0"])
def test_a_single_fold_is_trained_once_and_not_combined(run, fold):
    result, calls = run(MODE="training", MODEL="2d", TRAIN_FOLD=fold)
    assert result.returncode == 0, result.stdout + result.stderr
    assert trained_folds(calls) == [fold]
    assert len(calls) == 1


def test_cross_validation_trains_every_fold_then_combines_them(run):
    result, calls = run(MODE="training", MODEL="3d_fullres", TRAIN_FOLD="0,1,2,3,4")
    assert result.returncode == 0, result.stdout + result.stderr
    assert trained_folds(calls) == ["0", "1", "2", "3", "4"]
    # the combining step only finds the folds under the same plans, trainer and model
    train, combine = calls[0], calls[-1]
    assert " ".join(combine) == (
        "nnUNetv2_accumulate_crossval_results 007 -c 3d_fullres "
        "-p nnUNetResEncUNetMPlans -tr nnUNetTrainer -f 0 1 2 3 4"
    )
    assert train[1:3] == ["007", "3d_fullres"]
    for option in ["-p", "-tr"]:
        assert train[train.index(option) + 1] == combine[combine.index(option) + 1]


def test_a_failing_fold_stops_the_cross_validation(run):
    result, calls = run(
        MODE="training", MODEL="3d_fullres", TRAIN_FOLD="0,1,2,3,4", FAIL_FOLD="2"
    )
    assert result.returncode != 0
    assert trained_folds(calls) == ["0", "1", "2"]
    assert len(calls) == 3


def test_training_without_a_fold_fails(run):
    result, calls = run(MODE="training", MODEL="3d_fullres", TRAIN_FOLD="")
    assert result.returncode != 0
    assert calls == []
