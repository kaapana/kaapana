import importlib.util
import sys
from unittest.mock import MagicMock

from .generator import generate_ct
from .utils import KAAPANA_DIR

# The delete-from-pacs processing container is a plain script, so load its start.py
# under a module name of its own: test_DeleteFromMeta loads another container's
# start.py, and a shared name "start" would hand this test that module. Only the
# kaapanapy modules the script imports are mocked; mock_modules() would also replace
# `requests` for every test module collected after this one.
CONTAINER_START = (
    KAAPANA_DIR
    / "data-processing/kaapana-plugin/processing-containers/delete-from-pacs/files/start.py"
)
for module in (
    "kaapanapy",
    "kaapanapy.helper",
    "kaapanapy.helper.HelperDcmWeb",
    "kaapanapy.settings",
):
    sys.modules[module] = MagicMock()
_spec = importlib.util.spec_from_file_location("delete_from_pacs_start", CONTAINER_START)
_start = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_start)
DeleteFromPacsOperator = _start.DeleteFromPacsOperator


def test_dicom_input_resolves_study_to_delete(tmp_path):
    """Raw DICOM input without metadata json must still produce a PACS delete request."""
    study_uid = "1.2.826.0.1.3680043.8.498.1"
    generate_ct(
        tmp_path / "batch" / "series" / "in" / "series.dcm",
        {"StudyInstanceUID": study_uid},
    )

    op = DeleteFromPacsOperator(delete_complete_study=True)
    op.conf = {"project_form": {"id": "project-1"}, "workflow_form": {}}
    op.workflow_dir, op.batch_name, op.operator_in_dir = str(tmp_path), "batch", "in"
    op.dcmweb_helper = MagicMock()

    op.start()

    op.dcmweb_helper.delete_study.assert_called_once_with(
        project_id="project-1", study_uid=study_uid
    )
