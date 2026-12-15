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
