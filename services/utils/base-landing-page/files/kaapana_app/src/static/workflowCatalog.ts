/**
 * Human-readable metadata for the workflows offered on the Run Workflow page.
 *
 * The workflow backend hands the landing page bare Airflow DAG ids: `/get-dags`
 * returns a sorted list of strings and `/get-ui-form-schemas` returns only each
 * DAG's `ui_forms`. Neither carries a title, a description or a category, and
 * virtually no DAG in the platform sets Airflow's own `description=`, so the
 * page carries its own map instead of showing machine ids in a flat dropdown.
 *
 * The map is a lookup, never a filter: a site can install extensions and author
 * DAG Studio workflows this file has never heard of, and those must still be
 * offered. Anything missing falls back to a title derived from the id and the
 * `Other` category, which is what `workflowMeta()` guarantees.
 */

export interface WorkflowMeta {
  title: string;
  category: string;
  description: string;
}

/** Category used for every DAG the catalog does not know. */
export const OTHER_CATEGORY = "Other";

/**
 * Order the picker lists its category headings in. Categories used by a catalog
 * entry but missing here would sort to the end, which the catalog test forbids.
 */
export const WORKFLOW_CATEGORY_ORDER: string[] = [
  "Analysis",
  "Evaluation",
  "Anonymization",
  "Data",
  "Import & Export",
  "Quality & Metadata",
  "Federated",
  "Service",
  OTHER_CATEGORY,
];

export const WORKFLOW_CATALOG: Record<string, WorkflowMeta> = {
  // --- Analysis ---------------------------------------------------------
  "nnunet-predict": {
    title: "nnU-Net Predict",
    category: "Analysis",
    description:
      "Runs an installed nnU-Net model over a dataset and writes the predicted segmentations back to the platform.",
  },
  "nnunet-training": {
    title: "nnU-Net Training",
    category: "Analysis",
    description:
      "Trains an nnU-Net model on a dataset of images and matching segmentations.",
  },
  "nnunet-ensemble": {
    title: "nnU-Net Ensemble",
    category: "Analysis",
    description: "Combines the predictions of several nnU-Net models into one result.",
  },
  "nnunet-install-model": {
    title: "Install nnU-Net Model",
    category: "Analysis",
    description: "Installs a pre-trained nnU-Net model so that Predict can use it.",
  },
  "nnunet-uninstall-models": {
    title: "Uninstall nnU-Net Models",
    category: "Analysis",
    description: "Removes installed nnU-Net models from the project.",
  },
  "total-segmentator-v2": {
    title: "TotalSegmentator v2",
    category: "Analysis",
    description: "Segments anatomical structures in CT images with a pre-selected list of tasks.",
  },
  "body-and-organ-analysis": {
    title: "Body and Organ Analysis",
    category: "Analysis",
    description: "Runs the body and organ analysis (BOA) pipeline on CT images.",
  },
  "body-and-organ-analysis-auto": {
    title: "Body and Organ Analysis (automatic)",
    category: "Analysis",
    description: "The BOA pipeline as it is triggered automatically for incoming CT images.",
  },
  "bodypart-regression": {
    title: "Body Part Regression",
    category: "Analysis",
    description: "Estimates which part of the body a scan covers.",
  },
  "fastsurfer-brain-segmentation": {
    title: "FastSurfer Brain Segmentation",
    category: "Analysis",
    description: "Anatomical brain segmentation of MR images with FastSurfer.",
  },
  "classification-training": {
    title: "Classification Training",
    category: "Analysis",
    description: "Trains a ResNet18 classification model on 2D or 3D images using tags as labels.",
  },
  "classification-inference": {
    title: "Classification Inference",
    category: "Analysis",
    description: "Applies a trained classification model to a dataset.",
  },
  "radiomics-dcmseg": {
    title: "Radiomics",
    category: "Analysis",
    description: "Calculates radiomics features from DICOM segmentation objects.",
  },
  registration: {
    title: "Image Registration",
    category: "Analysis",
    description: "Registers images of a dataset onto a common reference.",
  },
  "mitk-flow": {
    title: "MITK Flow",
    category: "Analysis",
    description: "Opens an MITK workbench with a task list of segmentation tasks.",
  },
  "faden-register-and-analyze": {
    title: "FADEN Register and Analyze",
    category: "Analysis",
    description: "Registration and analysis pipeline of the RACOON FADEN use case.",
  },
  "script-runner": {
    title: "Run Python Script",
    category: "Analysis",
    description: "Executes a Python script provided by the user against a dataset.",
  },

  // --- Evaluation -------------------------------------------------------
  "evaluate-segmentations": {
    title: "Evaluate Segmentations",
    category: "Evaluation",
    description: "Compares predicted segmentations against reference segmentations.",
  },
  "evaluate-predictions": {
    title: "Evaluate Predictions",
    category: "Evaluation",
    description: "Scores model predictions against the reference annotations of a dataset.",
  },

  // --- Anonymization ----------------------------------------------------
  "deface-ct-mr-totalsegmentator": {
    title: "Deface CT/MR (TotalSegmentator)",
    category: "Anonymization",
    description: "Removes facial features from CT and MR images using TotalSegmentator.",
  },
  "deface-mr-pydeface": {
    title: "Deface MR (pydeface)",
    category: "Anonymization",
    description: "Removes facial features from MR images using pydeface.",
  },
  "anonymize-sites": {
    title: "Anonymize Site Names",
    category: "Anonymization",
    description: "Replaces the InstitutionName DICOM tag with 'ANONYMOUS'.",
  },
  "tag-admin-only-series": {
    title: "Tag Admin-Only Series",
    category: "Anonymization",
    description:
      "Tags series that are mapped to the admin project only, so they appear in the gallery view.",
  },

  // --- Data -------------------------------------------------------------
  "tag-dataset": {
    title: "Tag Dataset",
    category: "Data",
    description: "Adds or removes tags on every series of a dataset.",
  },
  "tag-train-test-split-dataset": {
    title: "Tag Train/Test Split",
    category: "Data",
    description: "Splits a dataset into training and test parts by tagging its series.",
  },
  "tag-seg-ct-tuples": {
    title: "Tag Segmentation/CT Pairs",
    category: "Data",
    description: "Tags CT series together with the segmentations that belong to them.",
  },
  "delete-series": {
    title: "Delete Series",
    category: "Data",
    description: "Permanently deletes the selected series from the platform.",
  },
  "uids-to-dataset": {
    title: "UIDs to Dataset",
    category: "Data",
    description: "Assigns the series UIDs listed in a text file to a dataset.",
  },
  "uids-to-dataset-missing-seg": {
    title: "UIDs to Dataset (missing segmentations)",
    category: "Data",
    description: "Builds a dataset from the listed series that have no segmentation yet.",
  },
  "print-dataset-series-uids": {
    title: "Print Dataset Series UIDs",
    category: "Data",
    description: "Writes the series UIDs of a dataset to the workflow log.",
  },
  "project-dicom-transfer": {
    title: "Transfer DICOM to Project",
    category: "Data",
    description: "Copies DICOM data from one project into another.",
  },
  "project-minio-transfer": {
    title: "Transfer Files to Project",
    category: "Data",
    description: "Copies files in object storage from one project into another.",
  },
  "generate-thumbnail": {
    title: "Generate Thumbnails",
    category: "Data",
    description: "Creates the preview images shown in the dataset gallery.",
  },
  "query-pacs": {
    title: "Query PACS",
    category: "Data",
    description: "Queries a connected PACS and imports the matching studies.",
  },

  // --- Import & Export --------------------------------------------------
  "import-dicoms-from-data-upload": {
    title: "Import Uploaded DICOMs",
    category: "Import & Export",
    description: "Imports DICOM files from the upload area into the platform.",
  },
  "import-niftis-from-data-upload": {
    title: "Import Uploaded NIfTIs",
    category: "Import & Export",
    description: "Converts uploaded NIfTI files to DICOM and imports them.",
  },
  "import-wsi": {
    title: "Import Whole Slide Images",
    category: "Import & Export",
    description: "Converts whole slide images to DICOM format and imports them.",
  },
  "download-selected-files": {
    title: "Download Selected Files",
    category: "Import & Export",
    description: "Packs the selected series into an archive for download.",
  },
  "send-dicom": {
    title: "Send DICOM",
    category: "Import & Export",
    description: "Sends the selected series to an external DICOM node.",
  },
  "send-data-to-mint": {
    title: "Send Data to MINT",
    category: "Import & Export",
    description: "Transfers the selected data to the MINT partner system.",
  },
  "send-data-to-imfusion": {
    title: "Send Data to ImFusion",
    category: "Import & Export",
    description: "Transfers the selected data to the ImFusion partner system.",
  },
  "send-data-to-curamate": {
    title: "Send Data to Curamate",
    category: "Import & Export",
    description: "Transfers the selected data to the Curamate partner system.",
  },
  "export-series-uids": {
    title: "Export Series UIDs",
    category: "Import & Export",
    description: "Writes all series UIDs from the search index to a text file in object storage.",
  },
  "export-airflow-logs": {
    title: "Export Workflow Logs",
    category: "Import & Export",
    description: "Exports the task logs of a workflow run to object storage.",
  },

  // --- Quality & Metadata -----------------------------------------------
  "validate-dicoms": {
    title: "Validate DICOMs",
    category: "Quality & Metadata",
    description: "Checks the selected series against the DICOM standard and stores the findings.",
  },
  "clear-validation-results": {
    title: "Clear Validation Results",
    category: "Quality & Metadata",
    description: "Removes the validation findings stored for the selected series.",
  },
  "find-os-pacs-inconsistencies": {
    title: "Find Index/PACS Inconsistencies",
    category: "Quality & Metadata",
    description: "Compares the search index against the DICOM store and reports what differs.",
  },
  "collect-metadata": {
    title: "Collect Metadata",
    category: "Quality & Metadata",
    description: "Collects the metadata of a dataset and stores it in object storage.",
  },
  "advanced-collect-metadata": {
    title: "Collect Segmentation Metadata",
    category: "Quality & Metadata",
    description:
      "Collects metadata from DICOM segmentation objects and stores the result in object storage.",
  },
  "extract-scanparameter": {
    title: "Extract Scan Parameters",
    category: "Quality & Metadata",
    description: "Extracts acquisition parameters from the selected series.",
  },
  "custom-registry-example": {
    title: "Custom Registry Example",
    category: "Quality & Metadata",
    description: "Test workflow that pulls a container from a custom registry.",
  },

  // --- Federated --------------------------------------------------------
  "nnunet-federated": {
    title: "nnU-Net Federated Training",
    category: "Federated",
    description: "Trains an nnU-Net model across several instances without moving image data.",
  },
  "radiomics-federated-central": {
    title: "Federated Radiomics",
    category: "Federated",
    description: "Calculates radiomics features on federated instances.",
  },
  "advanced-collect-metadata-federated": {
    title: "Federated Segmentation Metadata",
    category: "Federated",
    description: "Collects segmentation metadata on federated instances.",
  },
  "federated-setup-central-test": {
    title: "Test Federated Setup (central)",
    category: "Federated",
    description: "Checks the federated setup from the central instance.",
  },
  "federated-setup-node-test": {
    title: "Test Federated Setup (node)",
    category: "Federated",
    description: "Checks the federated setup from a node instance.",
  },

  // --- Service ----------------------------------------------------------
  "jip-heartbeat": {
    title: "Heartbeat Signal",
    category: "Service",
    description: "Sends an 'is alive' signal for this node to the monitoring chat.",
  },
  "service-mint-xml-parser": {
    title: "MINT XML Parser",
    category: "Service",
    description: "Parses MINT XML documents arriving at the platform.",
  },
};

/**
 * Title for a DAG the catalog does not list: `nnunet-predict` -> `Nnunet Predict`.
 * Deliberately dumb - it only has to be more readable than the raw id, and the
 * id itself stays visible next to it in the picker.
 */
export function humanizeDagId(dagId: string): string {
  return dagId
    .split(/[-_]/)
    .filter((part) => part.length > 0)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

/** Catalog entry for a DAG id, or a generated one so unknown DAGs stay usable. */
export function workflowMeta(dagId: string): WorkflowMeta {
  return (
    WORKFLOW_CATALOG[dagId] || {
      title: humanizeDagId(dagId),
      category: OTHER_CATEGORY,
      description: "",
    }
  );
}

/** True if `query` matches the DAG's title, id or category (case-insensitive). */
export function matchesWorkflowQuery(dagId: string, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) {
    return true;
  }
  const meta = workflowMeta(dagId);
  return [dagId, meta.title, meta.category, meta.description].some((field) =>
    field.toLowerCase().includes(needle)
  );
}

export interface WorkflowGroup {
  category: string;
  workflows: { dagId: string; meta: WorkflowMeta }[];
}

/**
 * Groups DAG ids into the categories the picker draws, in
 * `WORKFLOW_CATEGORY_ORDER`, dropping categories that stay empty. The input is
 * always the list the backend offered, never the catalog keys.
 */
export function groupWorkflows(dagIds: string[]): WorkflowGroup[] {
  const byCategory: Record<string, { dagId: string; meta: WorkflowMeta }[]> = {};
  dagIds.forEach((dagId) => {
    const meta = workflowMeta(dagId);
    if (!byCategory[meta.category]) {
      byCategory[meta.category] = [];
    }
    byCategory[meta.category].push({ dagId, meta });
  });

  const known = WORKFLOW_CATEGORY_ORDER.filter((category) => byCategory[category]);
  const unknown = Object.keys(byCategory)
    .filter((category) => WORKFLOW_CATEGORY_ORDER.indexOf(category) === -1)
    .sort();

  return known.concat(unknown).map((category) => ({
    category,
    workflows: byCategory[category].sort((a, b) => a.meta.title.localeCompare(b.meta.title)),
  }));
}
