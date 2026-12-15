"""Pins which model folder, folds and checkpoint simple_predict.py predicts each image with."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).parents[1]
    / "data-processing/processing-pipelines/nnunet/processing-containers/nnunet"
    / "files/simple_predict.py"
)
TRAINER = "nnUNetTrainer__nnUNetResEncUNetMPlans__3d_fullres"
# Stands in for nnU-Net: records each prediction and needs the files the real one loads.
PREDICTOR = """
import json, os

class nnUNetPredictor:
    def __init__(self, **kwargs):
        pass

    def initialize_from_trained_model_folder(self, model, use_folds, checkpoint_name):
        folds = [use_folds] if isinstance(use_folds, str) else list(use_folds)
        for name in ["dataset.json", "plans.json"]:
            assert os.path.isfile(os.path.join(model, name))
        for fold in folds:
            assert os.path.isfile(os.path.join(model, f"fold_{fold}", checkpoint_name))
        self.call = {"model": str(model), "folds": folds, "checkpoint": checkpoint_name}

    def predict_from_files(self, input_dir, output_dir, **kwargs):
        os.makedirs(output_dir, exist_ok=True)
        self.call.update(images=sorted(os.listdir(input_dir)), output=output_dir)
        with open(os.environ["CALLS"], "a") as f:
            f.write(json.dumps(self.call) + "\\n")
"""


def make_model(parent, dataset, folds, checkpoint="checkpoint_final.pth"):
    model = parent / dataset / TRAINER
    model.mkdir(parents=True)
    for fold in folds:
        (model / fold).mkdir()
        (model / fold / checkpoint).touch()
    (model / "dataset.json").write_text(
        json.dumps({"labels": {"background": 0, "liver": 1}})
    )
    (model / "plans.json").write_text("{}")
    return model


def make_images(parent, names):
    for name in names:
        (parent / name / "ct").mkdir(parents=True)
        (parent / name / "ct" / f"{name}.nii.gz").touch()


@pytest.fixture
def predict(tmp_path):
    stubs = tmp_path / "stubs"
    (stubs / "nnunetv2/inference").mkdir(parents=True)
    (stubs / "nnunetv2/inference/predict_from_raw_data.py").write_text(PREDICTOR)
    (stubs / "torch.py").write_text("def device(*args): pass\n")
    (stubs / "nibabel.py").touch()
    (stubs / "numpy.py").touch()
    calls = tmp_path / "calls"

    def predict(**env):
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(stubs),
            "CALLS": str(calls),
            "WORKFLOW_DIR": str(tmp_path / "workflow"),
            "BATCH_NAME": "batch",
            "OPERATOR_OUT_DIR": "nnunet-inference",
            "INPUT_MODALITY_DIRS": "ct",
            # what NnUnetOperator passes for an unset train_fold
            "TRAIN_FOLD": "None",
            **env,
        }
        result = subprocess.run(
            [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True
        )
        lines = calls.read_text().splitlines() if calls.exists() else []
        return result, [json.loads(line) for line in lines]

    return predict


@pytest.fixture
def predict_installed(tmp_path, predict):
    """Runs the script as nnunet-predict does, on an installed model chosen in the form."""

    def predict_installed(images=("image1",), **env):
        make_images(tmp_path / "workflow/batch", images)
        return predict(
            TASK_IDS=f"Dataset001_test---{TRAINER}",
            # an absolute folder replaces the fixed /models/nnUNet of the pod
            MODELS_DIR=str(tmp_path / "models"),
            **env,
        )

    return predict_installed


def test_every_image_of_the_dataset_is_predicted(tmp_path, predict_installed):
    model = make_model(tmp_path / "models", "Dataset001_test", ["fold_all"])
    images = ["image1", "image2", "image3"]
    result, calls = predict_installed(images)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["images"] for call in calls] == [[f"{i}_0000.nii.gz"] for i in images]
    for call in calls:
        assert call["model"] == str(model)
        assert call["folds"] == ["all"]
        seg_info = json.loads((Path(call["output"]) / "seg_info.json").read_text())
        assert seg_info["task_id"] == "Dataset001_test"
        assert seg_info["algorithm"] == f"Dataset001_test{TRAINER}"
        assert {"label_name": "liver", "label_int": "1"} in seg_info["seg_info"]


def test_an_element_without_nifti_does_not_stop_the_others(tmp_path, predict_installed):
    make_model(tmp_path / "models", "Dataset001_test", ["fold_all"])
    (tmp_path / "workflow/batch/image2").mkdir(parents=True)
    result, calls = predict_installed(["image1", "image3"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["images"] for call in calls] == [
        ["image1_0000.nii.gz"],
        ["image3_0000.nii.gz"],
    ]


FIVE_FOLDS = [f"fold_{fold}" for fold in range(5)]


@pytest.mark.parametrize(
    "folders, folds",
    [
        (["fold_all"], ["all"]),
        (["fold_0"], ["0"]),
        (FIVE_FOLDS, ["0", "1", "2", "3", "4"]),
        (FIVE_FOLDS + ["fold_all"], ["0", "1", "2", "3", "4"]),
    ],
)
@pytest.mark.parametrize(
    "checkpoint", ["checkpoint_final.pth", "checkpoint_latest.pth"]
)
def test_all_trained_folds_are_used(
    tmp_path, predict_installed, folders, folds, checkpoint
):
    model = make_model(tmp_path / "models", "Dataset001_test", folders, checkpoint)
    (model / "crossval_results_folds_0_1_2_3_4").mkdir()
    result, calls = predict_installed()
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(c["folds"], c["checkpoint"]) for c in calls] == [(folds, checkpoint)]


def test_final_and_latest_checkpoints_are_not_mixed(tmp_path, predict_installed):
    model = make_model(tmp_path / "models", "Dataset001_test", ["fold_0", "fold_1"])
    (model / "fold_2").mkdir()
    (model / "fold_2/checkpoint_latest.pth").touch()
    result, calls = predict_installed()
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(c["folds"], c["checkpoint"]) for c in calls] == [
        (["0", "1"], "checkpoint_final.pth")
    ]


def test_train_fold_selects_the_folds(tmp_path, predict_installed):
    make_model(tmp_path / "models", "Dataset001_test", FIVE_FOLDS)
    result, calls = predict_installed(TRAIN_FOLD="1,3")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["folds"] for call in calls] == [["1", "3"]]


@pytest.mark.parametrize("train_fold", ["None", "0,1"])
def test_a_missing_checkpoint_stops_with_a_message(
    tmp_path, predict_installed, train_fold
):
    folds = [] if train_fold == "None" else ["fold_0"]
    make_model(tmp_path / "models", "Dataset001_test", folds)
    result, calls = predict_installed(TRAIN_FOLD=train_fold)
    assert result.returncode == 1
    assert "# Could not find a" in result.stdout
    assert calls == []


def test_ensemble_predicts_each_model_with_its_own_folds(tmp_path, predict):
    workflow = tmp_path / "workflow"
    make_images(workflow / "nnunet-dataset", ["image1", "image2"])
    first = make_model(workflow / "batch/a/model-exports", "Dataset001_a", ["fold_all"])
    second = make_model(workflow / "batch/b/model-exports", "Dataset002_b", FIVE_FOLDS)
    result, calls = predict(MODELS_DIR="model-exports", INF_BATCH_DATASET="True")
    assert result.returncode == 0, result.stdout + result.stderr
    images = ["image1_0000.nii.gz", "image2_0000.nii.gz"]
    assert [(c["model"], c["folds"], c["images"]) for c in calls] == [
        (str(first), ["all"], images),
        (str(second), ["0", "1", "2", "3", "4"], images),
    ]
