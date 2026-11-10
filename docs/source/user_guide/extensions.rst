.. _extensions:

Extensions
##########

This section explains the types of Kaapana :term:`extensions<extension>` and how they work. 
For descriptions of available workflow and application extensions, refer to the :ref:`extensions_workflows` and :ref:`extensions_applications`. 
To learn how to integrate custom components into the platform as extensions, refer to the :ref:`application_dev_guide` and :ref:`workflow_dev_guide`.


The *Extension* functional unit in Kaapana serves as an app store. 
It allows users to install/uninstall applications, workflows, and even platforms (experimental feature). 
Technically, an extension is a `Helm chart <https://helm.sh/docs/topics/charts/>`_. 

Each extension in the Kaapana repository consists of two folders: :code:`docker` and :code:`<extension-name>-chart`. 
For more information about the file structure, refer to the Helm Charts section :ref:`helm_charts`.

There are two types of extensions:

1. :term:`Workflow Extensions<workflow-extension>`: Consist of single or multiple executable DAGs in `Apache Airflow <https://airflow.apache.org/>`_. After installing a workflow extension, you can see the DAGs available under Workflow Execution menu.
2. :term:`Applications<application>`: These provide additional functionalities such as opening a VS Code server, a JupyterLab notebook, or an MITK Workbench instance.

In addition to the distinction in type, there is also an distinction in maturiy, namely *stable* or *experimental*. 
Stable extensions **have been tested and maintained**, while experimental extensions are not. 
The filters on the Extensions page allow users to filter extensions based on type, maturiy, and hardware requirements, i.e. GPU or CPU. 
The extension list is updated in real time based on the selected filters. 
The Extensions page also displays the current Helm and Kubernetes status of each extension, such as :code:`Running`, :code:`Completed`, :code:`Failed`, or :code:`Error`.

.. note::

  Kaapana supports multi-installable extensions, which will have a "Launch" button instead of "Install".
  Each time a multi-installable extension is launched, it is deployed as a separate Helm release.
  Which multi-installable extensions are available to launch is controlled per project through a whitelist, managed by an admin from the Project Management interface.

.. hint::

  To install a specific version of an extension, use the dropdown in the version column.

.. hint::

  The platform can be configured to prefetch the container images of cached extensions in the background as soon as it starts up, so they are already available locally the first time you install or launch one.

The section :ref:`workflow_dev_guide` also explains how to write and add your own extensions.

Uploading Extensions to the Platform
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Kaapana also provides an experimental upload component for extensions. This allows users to upload both Docker images and Helm charts to the platform. Currently, this component only accepts two file types: ".tar" for exported images and ".tgz" for Helm charts.

This feature is intended to be used by **developers who have knowledge about configuring Helm charts and Kubernetes resources**. It is strongly recommended to read the following sections before uploading anything to platform: :ref:`helm_charts` and :ref:`how_to_dockerfile`

**Chart Upload:**

* Uploaded chart files are checked for basic safety measures, such as whether they are running any resource under the admin namespace. 
* To create a zipped chart file that can be uploaded to Kaapana, run the following Helm command inside the chart folder:

::

  helm dep up
  helm package .

.. hint::
  
  * If the build step is already completed, all the chart tgz files -and their respective folders- should be available under `kaapana/build/kaapana-admin-chart/kaapana-extension-collection/charts`. The structure should be the same with the DAGs and services already available there.
  * For any Kubernetes resource yaml inside the templates folder (i.e. deployment, job), the image tag should be referenced correctly (`example field that needs to be changed <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/develop/templates_and_examples/examples/services/hello-world/hello-world-chart/templates/deployment.yaml#L23>`_).



**Image Upload:**

* To save an image as a .tar file, use `docker <https://docs.docker.com/engine/reference/commandline/save/>`_ or `podman <https://docs.podman.io/en/latest/markdown/podman-save.1.html>`_.
* Uploaded images are automatically imported into the microk8s ctr environment (for details see the `images import command here <https://microk8s.io/docs/command-reference#heading--microk8s-ctr>`_) . 
* A useful command to check if the image is imported with the correct tag into the container runtime is :code:`microk8s ctr images ls | grep <image-tag>`

.. hint::
    Since the images uploaded via this component are not already available in a registry, the imagePullPolicy field in the corresponding Kubernetes resource yaml files (`example value to be changed <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/develop/templates_and_examples/examples/services/hello-world/hello-world-chart/templates/deployment.yaml#L24>`_) should be changed to :code:`IfNotPresent`.


If you have any issues regarding the upload mechanism, check :ref:`extension_container_upload_fail`.

Extension Parameters
^^^^^^^^^^^^^^^^^^^^

Introduced in version 0.2.0, Extensions support specifying parameters as environment variables. This functionality can be customized according to the requirements of the extension. Some examples of available parameters are :code:`task_ID`s for **nnUNet** and the :code:`gpu_container` field for **MITK Workbench**. Parameters can be of type :code:`string`, :code:`boolean`, :code:`single_selectable`, or :code:`multi_selectable`. Parameters should be defined in the values.yaml file of the chart. Each of them should follow this structure:

.. code-block::

  extension_params:
    <parameter_name>:
      default: <default_value>
      definition: "definition of the parameter"
      type: oneof (string, bool, list_single, list_multi)
      value: <value_entered_by_the_user>


.. _extensions_workflows:

Workflows
^^^^^^^^^

This is a list of built-in workflow-extensions, that can be installed.

.. note::

  The list of executable workflows in the :ref:`Workflow Execution <workflow_execution>` view is only refreshed once every minute.
  This interval is configurable as the parameter ``dag_dir_list_interval`` in the file `airflow.cfg <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/0.7.1/services/flow/airflow/airflow-chart/files/airflow.cfg>`_.


.. _extensions_clf_inference:

classification-inference
------------------------

| **Workflow Overview**
| A classification inference pipeline based on a trained model is executed.

| 1) DICOM data is fetched from the PACS
| 2) DICOM data is converted to .nifti
| 3) Images are preprocessed: resampled and normalized
| 4) The model runs inference on the input data
| 5) DICOM SEG objects are sent to the internal platform PACS

| **Input data:**  
| A trained classification model checkpoint

.. _extensions_clf_training:

classification-training
------------------------

| **Workflow Overview**
| A classification training pipeline based on ResNet18 is executed. The labels should be custom tags that can be added in the Datasets view.

| 1) DICOM data is fetched from the PACS
| 2) DICOM data is converted to .nifti
| 3) Images are preprocessed: resampled and normalized
| 4) The model is trained on the input data
| 5) DICOM SEG objects are sent to the internal platform PACS

| **Input data:**  
| A dataset with DICOM images and tags that represent the labels for classification. The tags should be added to the dataset in the Datasets view.

.. _extensions_export_airflow_logs:

export-airflow-logs
-------------------

| **Workflow Overview**
| Exports Airflow log files from previous workflow runs into a static HTML report in MinIO.
| If the selected filters match :code:`export-airflow-logs` runs, those logs are included as well.
| The filtering is intentionally simple and applied in this order:
| 1) Select run folders by :code:`target_dag_id_filter` (**required**).
| 2) Optionally narrow to one run via :code:`target_run_id_filter`.
| 3) Optionally narrow to one operator via :code:`target_task_id_filter`.
| 4) Optionally filter remaining files by logfile modification date/time:
|    :code:`log_date_from_filter` / :code:`log_date_to_filter` (UTC).
|    Date-only values are interpreted as midnight (00:00:00) UTC.
| 5) Run text matching on the remaining files using:
|    :code:`target_workflow_name_filter`, :code:`series_instance_uids_filter`,
|    and :code:`workflow_config_filter`.
|    All configured text terms must match (AND semantics).
|    A fast sample search is done first; full logfile scans are only used if needed.
| If no run matches, the workflow still succeeds and writes an HTML report with manifest and no run sections.

| **Output**
| Files are uploaded to MinIO under :code:`staticwebsiteresults` and can be viewed under "Workflows" --> "Workflow Results".
| The Workflow Results browser loads folders on demand, so large result trees may require expanding folders or loading more entries per directory.
| Each export run writes one timestamped HTML file containing all matched runs.
| The HTML report contains collapsible sections (run -> operator -> logfile),
| run numbering, per-run operator counts, error highlighting (run/operator),
| and line-based log highlighting for common severities.
| A collapsed **Export Manifest** section is embedded at the top of the HTML.
| No separate :code:`export_manifest.json` file is written.

| **Main Parameters**
| :code:`target_dag_id_filter` (required): target DAG name/folder to inspect.
| :code:`target_run_id_filter` (optional): exact target run ID filter.
| :code:`target_task_id_filter` (optional): restrict to one task/operator.
| :code:`target_workflow_name_filter` (optional): workflow ID term (Workflow List value).
| :code:`series_instance_uids_filter` (optional): comma/newline separated UID terms.
| :code:`workflow_config_filter` (optional): comma/newline separated additional terms.
| :code:`log_date_from_filter`, :code:`log_date_to_filter` (optional):
| UTC bounds based on logfile modification time.

body-and-organ-analysis
-----------------------
| **Method:** "BOA: Body and Organ Analysis"
| **Authors:**  Haubold, J., Baldini, G., Parmar, V., Schaarschmidt, B. M., Koitka, S., Kroll, L., van Landeghem, N., Umutlu, L., Forsting, M., Nensa, F., & Hosch, R.
| **Cite as:** Haubold, J., Baldini, G., Parmar, V., Schaarschmidt, B. M., Koitka, S., Kroll, L., van Landeghem, N., Umutlu, L., Forsting, M., Nensa, F., & Hosch, R. (2023). BOA: A CT-Based Body and Organ Analysis for Radiologists at the Point of Care. Investigative radiology, 10.1097/RLI.0000000000001040. Advance online publication. https://doi.org/10.1097/RLI.0000000000001040
| **Code:** `https://github.com/UMEssen/Body-and-Organ-Analysis/tree/main <https://github.com/UMEssen/Body-and-Organ-Analysis/tree/main>`_

**Workflow Overview:**

Runs inference on the CT images using all selected models. Submodels associated with the **"total"** model are only executed if they are explicitly selected **and** the **"total"** model is selected.
For each input series, a dedicated workflow is started.
For more information, check out their `repository <https://github.com/UMEssen/Body-and-Organ-Analysis/tree/main>`_.

#. Converts the DICOM input to a NIfTI file.
#. Executes the BOA command line tool on the input image.
#. Verifies the outputs:

   - Checks for invalid results, such as images with only background.
   - If *strict mode* is enabled, all `expected outputs <https://github.com/UMEssen/Body-and-Organ-Analysis/blob/main/documentation/pacs_integration.md#Outputs>`_ must be present to continue.
#. Converts all NIfTI segmentation results into a single DICOM SEG file.
#. Uploads the results:

   - The DICOM SEG file is uploaded to the PACS.
   - All other output files are uploaded to MinIO at :code:`<project-bucket>/body-and-organ-analysis/<dicom-series-uid>`.

.. _extensions_nnunet:

nnunet-predict
--------------
| **Method:** "Automated Design of Deep Learning Methods for Biomedical Image Segmentation"
| **Authors:**  Fabian Isensee, Paul F. Jäger, Simon A. A. Kohl, Jens Petersen, Klaus H. Maier-Hein
| **Cite as:** `arXiv:1904.08128 [cs.CV] <https://arxiv.org/abs/1904.08128>`_

| **Workflow Overview**
| A nnU-Net inference is executed.

| 1) Model is downloaded
| 2) DICOM is converted to .nifti files
| 3) The model runs inference on the input data
| 4) Segmentations are converted to DICOM Segmentation (DICOM SEG) objects
| 5) DICOM SEG objects are sent to the internal platform PACS

| **Input data:**  
| A trained nnU-Net model that is already installed via *nnunet-install-model* workflow.

nnunet-training
---------------
| **Method:** "Automated Design of Deep Learning Methods for Biomedical Image Segmentation"
| **Authors:**  Fabian Isensee, Paul F. Jäger, Simon A. A. Kohl, Jens Petersen, Klaus H. Maier-Hein
| **Cite as:** `arXiv:1904.08128 [cs.CV] <https://arxiv.org/abs/1904.08128>`_

| **Workflow Overview**
| A nnU-Net training is executed.

| 1) Segmentation objects are downloaded
| 2) Referenced DICOM images are downloaded
| 3) DICOM images are converted to .nifti files
| 4) Segmentation masks are converted to .nifti files
| 5) If specified in input form, segmentation masks are filtered based on keywords "Keep: <label>" and "Ignore: <label>"
| 6) If specified in input form, multiple labels are fused into a new label
| 7) If specified in input form, label are renamed
| 8) The segmentation masks are evaluated for overlapping segmentations and if the overlap is above a certain threshold, the segmentation object is removed from training data
| 9) nnU-Net training is planned and training data is preprocessed
| 10) The actual training is executed
| 11) The trained model is zipped
| 12) The zipped model is converted to a DICOM object
| 13) The DICOM object is sent to the internal platform PACS
| 14) A training report is generated
| 15) The model and training logs are uploaded to Minio
| 16) The training report is uploaded to a location, where it can be rendered by a static website
| 17) The training report is converted to a DICOM object 
| 18) The DICOM object is sent to the internal platform PACS

| **Input data:**  
| Segmentation objects. Please avoid overlapping segmentations and specify the segmentation labels that you want to use for the training in the *SEG* field.


nnunet-install-model
--------------------
| **Method:** "Automated Design of Deep Learning Methods for Biomedical Image Segmentation"
| **Authors:**  Fabian Isensee, Paul F. Jäger, Simon A. A. Kohl, Jens Petersen, Klaus H. Maier-Hein
| **Cite as:** `arXiv:1904.08128 [cs.CV] <https://arxiv.org/abs/1904.08128>`_

| **Workflow Overview**
| Models that are stored as DICOM files the internal PACS are installed into the *models* directory of Kaapana. 
| Installed models can be used in nnunet-predict workflow.

| **Input data:**
| Dataset that stores nnunet models as DICOM files. If the dataset contains any modality other than **OT**, the workflow will fail. Use the Datasets view to filter for the right model.

nnunet-uninstall-models
-----------------------
| **Method:** "Automated Design of Deep Learning Methods for Biomedical Image Segmentation"
| **Authors:**  Fabian Isensee, Paul F. Jäger, Simon A. A. Kohl, Jens Petersen, Klaus H. Maier-Hein
| **Cite as:** `arXiv:1904.08128 [cs.CV] <https://arxiv.org/abs/1904.08128>`_

| **Workflow Overview**
| Installed models inside the *models* directory of Kaapana are uninstalled. Models still persist in the internal PACS as DICOM files.

| **Input data:**
| Installed model name.

TotalSegmentator
----------------
| **Method:** "TotalSegmentator: robust segmentation of 104 anatomical structures in CT images"
| **Authors:**  Wasserthal J., Meyer M., Breit H., Cyriac J., Yang S., Segeroth M.
| **DOI:** `10.48550/arXiv.2208.05868 <https://arxiv.org/abs/2208.05868>`_
| **Code:** `https://github.com/wasserth/TotalSegmentator <https://github.com/wasserth/TotalSegmentator>`_

| **Workflow Overview**
| 1) Model is downloaded
| 2) DICOM is converted to .nrrd files
| 3) TotalSegmentator with all its subtasks is applied to the input data
| 4) .nrrd segmentations will be converted to DICOM Segmentation (DICOM SEG) object
| 5) DICOM SEGs will be sent to the internal platform PACS

| **Input data:**  
| Any **CT** scans.

TotalSegmentator v2
--------------------
| **Method:** "TotalSegmentator: robust segmentation of  117 (CT) and 50 (MR) body structures"
| **Authors:**  Wasserthal J., Meyer M., Breit H., Cyriac J., Yang S., Segeroth M.
| **DOI:** `10.48550/arXiv.2208.05868 <https://arxiv.org/abs/2208.05868>`_
| **Code:** `https://github.com/wasserth/TotalSegmentator <https://github.com/wasserth/TotalSegmentator>`_

| **Workflow Overview**
| 1) Model is downloaded.
| 2) DICOM is converted to NIfTI files
| 3) TotalSegmentator with selected its subtasks is applied to the input data
| 4) NIfTI segmentations will be converted to DICOM Segmentation (DICOM SEG) object
| 5) DICOM SEGs will be sent to the internal platform PACS

| **Input data:**  
| Any **CT** or **MR** scans.


.. _extensions_organseg:

Automatic organ segmentation (shapemodel-organ-seg)
---------------------------------------------------
| **Method:** "3D Statistical Shape Models Incorporating Landmark-Wise Random Regression Forests for Omni-Directional Landmark Detection"
| **Authors:**  Tobias Norajitra and Klaus H. Maier-Hein
| **DOI:** `10.1109/TMI.2016.2600502 <https://ieeexplore.ieee.org/document/7544533>`_

| **Workflow Overview**
| 1) DICOMs are converted to .nrrd files
| 2) Input images are normalized
| 3) Parallel segmentation of liver,spleen and kidneys (left and right)
| 4) .nrrd segmentations will be converted to DICOM Segmentation (DICOM SEG) object
| 5) DICOM SEGs are sent to the internal platform PACS

| **Input data:**  
| Filter for **abdominal CT** scans using the **Datasets** view. 


.. _extensions_radiomics:

Radiomics (radiomics-dcmseg)
----------------------------

| **Workflow Overview**
| 1) Selected DICOM SEGs are converted to .nrrd files
| 2) Corresponding CT file is downloaded form the PACS
| 3) Downloaded CT files are converted to \*.nrrd
| 4) Radiomics is applied on selected DICOMs
| 5) Extracted radiomics data are pushed to the bucket *radiomics* in Minio and can be downloaded there

| **Input data:**  
| DICOM Segmentations 

.. _extensions_mitk_flow:

MITK Flow
---------
| **Workflow Overview**
| 1) A MITK instance is launched within a noVNC application
| 2) Access the noVNC application with MITK running through the Pending applications page
| 3) In MITK, load the first task from the Kaapana Task List **Load task 1/x**
| 4) Modify or create segmentations
| 5) Accept the segmentations by clicking **Accept segmentation**. Only accepted segmentations are stored
| 6) Load the next task
| 7) After completing manual interactions, click **Finish Manual Interaction** on the Pending applications page. Newly created segmentations are uploaded to the PACS

| **Notes:**
| The *mitk-flow* workflow aims to generate segmentations using MITK tools.
| Inside the initialized MITK application, a task list is created, containing all series selected in the workflow. Depending on the input data, there are two possibilities to create new segmentations:

| 1) If the input data is an image series, a new segmentation can be directly created.
| 2) If a segmentation is selected as input data, the corresponding image and segmentation are preloaded. The modified segmentation is then stored as a new segmentation in the PACS.

| Once you have completed your work with all series (all tasks are done), all accepted segmentations will be sent to the PACS upon finishing the manual interaction.
| In the datasets view, the segmentations are tagged as "MITK-flow".
| If no segmentations were created or no project was saved, the **workflow will fail** because the :code:`DcmSendOperator` fails when no data is sent.


| **Input data:**  
| DICOMs

.. _extensions_uids_to_dataset:

UIDs to Dataset (uids-to-dataset)
---------------------------------

| **Workflow Overview**
| Assigns series UIDs listed in a text file to a dataset. The text file should contain a comma-separated or whitespace-separated list of DICOM Series Instance UIDs and must be uploaded to MinIO before triggering the workflow.

| 1) The specified text file is downloaded from MinIO
| 2) Series UIDs are parsed from the file
| 3) Each series UID is verified against OpenSearch to check if it exists in the index
| 4) Verified series UIDs are added to the specified dataset
| 5) Result files (found/not found UIDs and final dataset contents) are uploaded to MinIO under :code:`uids_to_dataset/`

| **Parameters:**
| - **Dataset Name**: The name of the dataset to which the series UIDs will be added (default: :code:`TEST_DATASET`).
| - **File**: The name of the text file in MinIO containing the comma-separated or whitespace-separated series UIDs (default: :code:`ids_to_dataset.txt`).
| - **Add Missing**: If enabled, series UIDs that are not found in OpenSearch will still be added to the dataset (default: :code:`False`).
| - **Only OS**: If enabled, only checks whether the series UIDs exist in OpenSearch without adding them to a dataset (default: :code:`False`).

| **Input data:**
| A text file containing comma-separated or whitespace-separated DICOM Series Instance UIDs, uploaded to the project bucket in MinIO.

| **Output data:**
| The workflow produces the following result files in MinIO:
| - :code:`found_in_opensearch.txt` — UIDs that were found in OpenSearch
| - :code:`not_found_in_opensearch.txt` — UIDs that were not found in OpenSearch
| - :code:`in_dataset_<dataset_name>.txt` — UIDs currently in the dataset after the workflow completes

Print Dataset Series UIDs (print-dataset-series-uids)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

| **Workflow Overview**
| Exports and prints Series Instance UIDs from either a selected dataset or directly selected identifiers.

| **Input data:**
| - :code:`data_form.dataset_name` or :code:`data_form.identifiers`
| - :code:`project_form` (required when :code:`dataset_name` is used, to query the backend dataset API)

| **Main behavior:**
| 1) If :code:`dataset_name` is set, identifiers are fetched from the backend dataset endpoint.
| 2) Otherwise, identifiers from :code:`data_form.identifiers` are used directly.
| 3) A UID text file is written to operator output.
| 4) A :code:`summary.json` file is written with total and unique UID counts.
| 5) Output files are uploaded to MinIO under :code:`print_dataset_series_uids/`.

| **Output data:**
| - UID text file with filename :code:`<dataset_name>` (sanitized) or :code:`selected_identifiers`
| - :code:`summary.json`

UIDs to Dataset Missing SEG (uids-to-dataset-missing-seg)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

| **Workflow Overview**
| Adds input series UIDs to an output dataset only if no matching SEG exists for the same patient that references the input series.

| **Input data:**
| - Selected series metadata from :code:`GetInputOperator`
| - :code:`project_form.opensearch_index`
| - :code:`workflow_form` fields:
|   :code:`output_dataset`, :code:`seg_series_description`, :code:`annotation_label`,
|   :code:`custom_match_attributes`, :code:`custom_match_value`, :code:`use_regex`

| **Main behavior:**
| 1) Input metadata is loaded and unique source series are collected.
| 2) SEG candidates are queried in OpenSearch by patient and SEG modality.
| 3) SEG-reference matching is validated via :code:`ReferencedSeriesSequence` containing the source :code:`SeriesInstanceUID`.
| 4) Optional SEG attribute filters are applied (exact normalized match or regex, depending on :code:`use_regex`).
| 5) Only series without matching SEG are added to :code:`output_dataset`.
| 6) Detailed decision and summary reports are written and uploaded to MinIO under :code:`uids_to_dataset_missing_seg/`.

| **Output data:**
| - :code:`added_series_uids.txt`
| - :code:`skipped_existing_seg_series_uids.txt`
| - :code:`decisions.json`
| - :code:`summary.json`

.. _extensions_export_series_uids:

Export Series UIDs (export-series-uids)
---------------------------------------

| **Workflow Overview**
| Exports all DICOM Series Instance UIDs from the configured OpenSearch index and saves them as a text file in the project bucket in MinIO.

| 1) Queries all documents from the current projects OS index
| 2) Extracts :code:`SeriesInstanceUID` values from each document
| 3) De-duplicates and sorts the collected UIDs
| 4) Writes the UIDs to :code:`series_instance_uids.txt` (one UID per line)
| 5) Uploads the file to MinIO

| **Input data:**
| No selected input is required. The workflow reads directly from the project OpenSearch index.

| **Output data:**
| A text file uploaded to the project bucket in MinIO at:
| :code:`<task_id>/<run_id>/series_instance_uids.txt`

.. _extensions_script_runner:

Script Runner (script-runner)
-----------------------------

| **Workflow Overview**
| A generic workflow for executing a custom Python script on selected DICOM data. The script must be uploaded to MinIO beforehand. This extension requires a GPU.

| 1) DICOM data is fetched from the PACS
| 2) The specified Python script is downloaded from MinIO
| 3) DICOM data is converted to NIfTI format by :code:`convert_mri_operator`
| 4) The script-runner executes :code:`python <script>` (without appending CLI args)
| 5) Results are uploaded to MinIO

| **Parameters:**
| - **Script File**: Relative path to the script inside the downloaded MinIO folder (required).
| - **Script Parameters**: Optional parameters exported as environment variables. Supported formats are :code:`--key=value`, :code:`--key value`, and :code:`key=value`.
| - **Single Execution**: Forwarded as environment variable :code:`SINGLE_EXECUTION` (default: :code:`False`).

| **Script Runtime Contract:**
| - Input channel: exactly one channel, provided by :code:`convert_mri_operator` via :code:`OPERATOR_IN_DIR`.
| - Standard Kaapana environment variables are available, especially :code:`WORKFLOW_DIR`, :code:`BATCH_NAME`, :code:`OPERATOR_IN_DIR`, and :code:`OPERATOR_OUT_DIR`.
| - Entries from **Script Parameters** are converted to environment variables (normalized to uppercase, non-alphanumeric characters replaced with :code:`_`).
| - Example: :code:`--model=my-net --threshold 0.5 dry_run=true` becomes :code:`MODEL=my-net`, :code:`THRESHOLD=0.5`, :code:`DRY_RUN=true`.

| **Input data:**
| DICOM series selected in the Datasets view (converted to NIfTI for the script input), and a Python script uploaded to the project bucket in MinIO.

| **Output data:**
| Results produced by the script in :code:`OPERATOR_OUT_DIR` are uploaded to MinIO.

.. _extensions_registration:

Image Registration (registration)
----------------------------------

| **Workflow Overview**
| Registers moving images to a fixed (target) image using rigid or affine registration. For each selected target series, related moving images are found based on the configured search policy and optional filters.

| 1) The fixed (target) DICOM series is fetched from the PACS
| 2) Related moving images are retrieved based on the search policy (e.g. by study UID or patient UID)
| 3) Fixed and moving DICOM images are converted to NIfTI format
| 4) DICOM metadata is extracted from the moving images
| 5) Registration is performed (rigid or affine)
| 6) Registered images are converted back to DICOM format
| 7) Registered DICOM images are sent to the internal platform PACS

| **Parameters:**
| - **Registration Algorithm**: The registration algorithm to use — :code:`rigid` or :code:`affine` (default: :code:`rigid`).
| - **Search Policy**: How to select the moving images — :code:`study_uid` or :code:`patient_uid` (default: :code:`study_uid`).
| - **TAGs**: Only use images that have at least one of the specified tags as moving images. Format: :code:`["TAG1", "TAG2"]`. An empty list :code:`[]` means no filtering (default: :code:`[]`).
| - **Modalities**: Only use images that have any of the specified modalities as moving images. Format: :code:`["CT", "MR"]`. An empty list :code:`[]` means no filtering (default: :code:`[]`).
| - **New Study UID**: If enabled, a new Study Instance UID is generated for the registered images instead of reusing the original one (default: :code:`True`).
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`True`).

| **Input data:**
| DICOM series selected in the Datasets view (used as the fixed/target images).

.. _extensions_fastsurfer:

FastSurfer Brain Segmentation (fastsurfer)
------------------------------------------
| **Method:** "FastSurfer - A fast and accurate deep learning based neuroimaging pipeline"
| **Authors:**  Henschel L, Conjeti S, Estrada S, Diers K, Fischl B, Reuter M
| **DOI:** `10.1016/j.neuroimage.2020.117012 <https://doi.org/10.1016/j.neuroimage.2020.117012>`_
| **Code:** `https://github.com/Deep-MI/FastSurfer <https://github.com/Deep-MI/FastSurfer>`_

| **Workflow Overview**
| Runs FastSurfer deep learning–based brain segmentation on T1-weighted MRI scans. This extension requires a GPU.

| 1) DICOM data is fetched from the PACS
| 2) DICOM data is converted to NIfTI format
| 3) FastSurfer segmentation is applied to the input image
| 4) The resulting multi-label segmentation is converted to a DICOM SEG object
| 5) The DICOM SEG is sent to the internal platform PACS
| 6) Statistical output files (:code:`.stats`) are uploaded to MinIO

| **Parameters:**
| - **Flags**: Additional FastSurfer command-line flags (optional).
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`False`).

| **Input data:**
| **T1-weighted MR** scans only.

.. _extensions_ct_mr_deface:

CT/MR Defacing (ct-mr-deface)
-----------------------------
| This extension provides two dedicated workflows:
| - :code:`deface-mr-pydeface` (MR only)
| - :code:`deface-ct-mr-totalsegmentator` (CT and MR)

MR Defacing with pydeface (deface-mr-pydeface)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
| **Method:** `pydeface <https://github.com/poldracklab/pydeface>`_
| **Citation:** `10.5281/zenodo.3524401 <https://doi.org/10.5281/zenodo.3524401>`_

| **Workflow Overview**
| 1) DICOM data is fetched from the PACS
| 2) DICOM data is converted to NIfTI format
| 3) pydeface is applied to MR input images
| 4) Defaced NIfTI images are converted back to DICOM
| 5) Defaced DICOM images are sent to the internal platform PACS

| **Parameters:**
| - **Publication confirmation**: Must be acknowledged before running the workflow.
| - **New Study UID**: If enabled, a new Study Instance UID is generated for defaced images instead of reusing the original one (default: :code:`True`).
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`True`).

| **Input data:**
| **MR** only.

CT/MR Defacing with TotalSegmentator (deface-ct-mr-totalsegmentator)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
| **Method:** `TotalSegmentator <https://github.com/wasserth/TotalSegmentator>`_
| **Publication:** "TotalSegmentator: robust segmentation of 104 anatomical structures in CT images"
| **Authors:** Wasserthal J., Meyer M., Breit H., Cyriac J., Yang S., Segeroth M.
| **DOI:** `10.48550/arXiv.2208.05868 <https://arxiv.org/abs/2208.05868>`_

| **Workflow Overview**
| 1) DICOM data is fetched from the PACS
| 2) DICOM data is converted to NIfTI format
| 3) TotalSegmentator defacing is applied using :code:`face` (CT) or :code:`face_mr` (MR)
| 4) Defaced NIfTI images are converted back to DICOM
| 5) Defaced DICOM images are sent to the internal platform PACS

| **Parameters:**
| - **Publication confirmation**: Must be acknowledged before running the workflow.
| - **TotalSegmentator License Key**: Required because :code:`face` and :code:`face_mr` are licensed tasks.
| - **New Study UID**: If enabled, a new Study Instance UID is generated for defaced images instead of reusing the original one (default: :code:`True`).
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`True`).

| **Input data:**
| **CT** and **MR**.

.. _extensions_anonymize_sites:

Anonymize Sites in DICOMs (anonymize-sites)
--------------------------------------------

| **Workflow Overview**
| Replaces the :code:`InstitutionName` DICOM tag with :code:`ANONYMOUS` for all selected DICOM series. This is an **experimental** extension.

| 1) DICOM data is fetched from the PACS
| 2) The :code:`InstitutionName` tag is replaced with :code:`ANONYMOUS` in each DICOM file
| 3) Modified DICOM files are sent back to the internal platform PACS

| **Parameters:**
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`False`).

| **Input data:**
| Any DICOM series.

.. _extensions_auto_boa:

Auto BOA Workflow (auto-boa)
----------------------------

| **Workflow Overview**
| An automated variant of the :ref:`body-and-organ-analysis <extensions_nnunet>` workflow that is automatically triggered on incoming CT data. The workflow is not visible in the UI and is instead triggered by a rule that matches incoming DICOM series with the modality :code:`CT`. Before processing, it checks whether the series belongs to a registered project.

| 1) A trigger rule checks if the incoming series is a CT and matches the configured project list
| 2) DICOM data is converted to NIfTI format
| 3) The BOA (Body and Organ Analysis) pipeline is executed on the input image
| 4) BOA outputs are verified for validity
| 5) Segmentation results are converted to a DICOM SEG object
| 6) The DICOM SEG is sent to the internal platform PACS
| 7) Additional output files (:code:`.json`, :code:`.xlsx`, :code:`.pdf`) are uploaded to MinIO
| 8) Processed series are tagged (default tag: :code:`BOA_PROCESSED`)

| **Trigger rule:**
| The workflow is automatically triggered for incoming DICOM series matching modality :code:`CT`. The trigger rule configuration file specifies which projects are eligible and which BOA models to run (default: :code:`bca`).

| **Input data:**
| Any **CT** scans (automatically selected by the trigger rule).

.. _extensions_mint_xml_parser:

Mint XML Parser (mint-xml-parser-workflow)
------------------------------------------

| **Workflow Overview**
| A service workflow that is automatically triggered on incoming DICOM data from `Mint Medical <https://www.mint-medical.com>`_ (manufacturer: :code:`Mint Medical GmbH`, modality: :code:`OT`). It extracts embedded XML annotation data from the DICOM files, transforms it into CSV format using XSLT stylesheets, and uploads the results to MinIO. The workflow is not visible in the UI.

| 1) The trigger rule matches incoming DICOM series with manufacturer :code:`Mint Medical GmbH` and modality :code:`OT`
| 2) DICOM files are validated to confirm they originate from Mint Medical
| 3) Embedded XML data is extracted from the DICOM private tag :code:`(0x9071, 0x1000)`
| 4) The extracted XML is parsed and transformed to CSV using XSLT (Saxon)
| 5) The resulting XML and CSV files are uploaded to MinIO

| **Trigger rule:**
| The workflow is automatically triggered for incoming DICOM series with manufacturer :code:`Mint Medical GmbH` and modality :code:`OT`.

| **Input data:**
| DICOM files from Mint Medical (modality :code:`OT`, automatically selected by the trigger rule).

| **Output data:**
| - Extracted :code:`.xml` annotation files
| - Parsed :code:`.csv` files derived from the XML data, uploaded to MinIO

.. _extensions_racoon_monitoring_local_collector:

RACOON Monitoring Metrics Collector (racoon-monitoring-local-collector)
----------------------------------------------------------------------

| **Workflow Overview**
| A scheduled workflow that collects metrics from various RACOON software components on the local node and sends them as DICOM objects to the internal PACS and to the Mint PACS. The workflow runs as a daily cron job and is not visible in the UI.

| 1) Metrics are collected from multiple components in parallel (Windows server, JIP backend, Mint, CuraMate (formerly Satori), ImFusion)
| 2) All collected metrics are aggregated into a single text file including instance and version information
| 3) The aggregated metrics text file is converted to a DICOM object (modality :code:`OT`, patient name :code:`node-metrics`)
| 4) The DICOM object is sent to the internal platform PACS
| 5) The DICOM object is sent to the Mint PACS and from there to RACOON CENTRAL

| **Schedule:**
| Runs automatically once per day (:code:`@daily`).

| **Input data:**
| No user input required — metrics are scraped from configured endpoints automatically.

.. _extensions_racoon_monitoring_central_extractor:

RACOON Monitoring Metrics Extractor (racoon-monitoring-central-extractor)
-------------------------------------------------------------------------

| **Workflow Overview**
| A service workflow that extracts locally collected monitoring metrics from DICOM objects and pushes them to Prometheus. It is automatically triggered when monitoring DICOM data (modality :code:`OT`, patient name :code:`node-metrics`) arrives at the central platform. After extraction, the source DICOM objects are deleted from the PACS and metadata store.

| 1) The trigger rule matches incoming DICOM series with modality :code:`OT` and patient name :code:`node-metrics`
| 2) The DICOM data is fetched from the PACS
| 3) Binary metric data is extracted from the DICOM objects
| 4) Extracted metrics are parsed and pushed to Prometheus
| 5) The source DICOM study is deleted from the PACS
| 6) The corresponding metadata is deleted from OpenSearch

| **Trigger rule:**
| The workflow is automatically triggered for incoming DICOM series with modality :code:`OT` and patient name :code:`node-metrics`.

| **Parameters:**
| - **Single Execution**: If enabled, each series is processed separately (default: :code:`True`).

| **Input data:**
| Monitoring DICOM objects (automatically selected by the trigger rule, typically sent by the :ref:`RACOON Monitoring Metrics Collector <extensions_racoon_monitoring_local_collector>`).

.. _extensions_task_api:

Task API workflows
-------------------
| **register-dicoms**
| 1) Download dataset with the target image
| 2) Download dataset with the moving images that will be registerd to the target image
| 3) Convert dicom images to nrrd
| 4) Register moving images to the target image
| 5) Convert registered images from nrrd to dicom
| 6) Send registered images to the internal CTP server


| **test-task-operator:**
| Minimal workflow to test the Task API and the KaapanaTaskOperator

.. _extensions_classification:


.. _extensions_applications:

Applications
^^^^^^^^^^^^

.. _extensions_code_server:

Code server for Airflow
-----------------------

| **Purpose**
| The Code Server is used for developing and debugging Airflow DAGs and operators.  
  It runs a VS Code–compatible server inside a container and mounts the workflows directory of Kaapana.

| **Mount point:**  
| ``<fast_data_dir>/workflows``

| **Capabilities:**
| - Edit DAG files directly inside the Code Server.
| - Access the full workflow directory, including retained workflow data and downloaded models/scripts.
| - Inspect DAG definitions and troubleshoot failed workflows without starting an operator-specific Code Server.
| - Add and execute small scripts on the mounted data for testing and debugging.
| - The same tools as the Code Server for development: Python, R, Jupyter and the AI autocomplete and chat (see :ref:`extensions_dev_code_server_ai`).
| - Not intended for running production workloads.

| **Logs:**
| Logs are not directly accessible from within the Code Server.  
  Use the Kaapana platform UI or the Airflow UI to view log output.

| **VS Code settings:**
| If you want to use your custom VS Code settings inside the Code Server,  
  save them under ``/kaapana/app/.vscode/settings.json``.

.. _extensions_dev_code_server:

Code server for development
---------------------------

This extension provides a VS Code Server environment within the Kaapana platform for Python and R development. Users can explore and analyze data directly within the platform.

Overview
*********

This extension is designed for users who need an interactive coding environment similar to JupyterLab, but with the additional flexibility of VS Code. 
It utilizes `code-server <https://github.com/coder/code-server>`_ to bring VSCode in the browser.
The environment includes:

- Python 3 and R support
- Preinstalled Python, R, and Jupyter extensions in VSCode
- AI autocomplete and chat that run inside the platform (see :ref:`extensions_dev_code_server_ai`)
- Access to the project’s MinIO storage
- Ability to install additional Python or R packages

Preinstalled Components
************************

- **Pyhon Environment**

  - Python version: 3.x (installed via Ubuntu python3-full)
  - Virtual environment path: /opt/venv

- **Installed python packages**

  - numpy
  - pandas
  - scipy
  - matplotlib
  - jupyterlab
  - torch, torchvision, torchaudio

- **R Environment**

  - Installed from the official CRAN repository
  - Includes the languageserver package for IDE integration

- **VS Code Extensions**

  - `ms-python.python`
  - `ms-toolsai.jupyter`
  - `REditorSupport.r`
  - `ms-toolsai.jupyter-keymap`
  - `ms-toolsai.jupyter-renderers`
  - `Continue.continue` (AI assistant, pinned to 1.2.16)

.. _extensions_dev_code_server_ai:

AI Autocomplete and Chat
*************************

The `Continue <https://continue.dev>`_ extension uses the platform's shared Ollama service (:code:`ollama-service` in the services namespace).
No request leaves the platform, so it also works on offline platforms.

- **Autocomplete** (:code:`qwen2.5-coder:1.5b`): suggestions appear as grey text while typing; accept with :code:`Tab`. :code:`Ctrl+Alt+Space` asks for one explicitly.
- **Chat, edit and apply** (:code:`qwen2.5-coder:7b`): in the Continue sidebar.

The models run on the CPU and are shared by all users of the platform, so answers can take a few seconds.
The Continue sidebar only loads when the browser trusts the platform's TLS certificate.

Project Storage and Data Access
*********************************

You can launch multiple instances of Code-Server simultaneously for different usecases.
Upon launching of a new application you can specify a directory within the project-bucket in MinIO.
This directory is mounted directly into the Code Server at :code:`/kaapana/minio/` as a FUSE filesystem (via `rclone mount <https://rclone.org/commands/rclone_mount/>`_),
so files are read from and written to MinIO on demand instead of being copied to the instance.

* Changes made in the Code Server are visible in MinIO as soon as the file is written.
* Changes made directly in MinIO (e.g. by a workflow) become visible in the Code Server after the directory cache expires (30 seconds); refresh the explorer to see them.
* Only files currently being written are buffered locally; reads are streamed from MinIO, so even very large buckets can be accessed.
* A full-text search over :code:`/kaapana/minio/` reads every file it searches from MinIO.

Known Limitations of The Environment
**************************************

* JupyterLab VSCode Extension works as expected in Firefox.
  In Chrome, Jupyter notebook cells may fail to render with a Service Worker SSL error:

  .. code-block::

    Could not initialize webview: Error: Could not register service worker:
    SecurityError: Failed to register a ServiceWorker for scope (...)

  This is a known issue with `code-server`: https://github.com/coder/code-server/issues/3410

* The Jupyter extension does not automatically select the correct Python environment, therefore the users must manually choose `/opt/venv/bin/python` as the interpreter each time they open a notebook.
* The AI chat/agent sidebar introduced in newer `code-server` versions cannot currently be turned off via settings.
  Even with configuration options such as:

  .. code-block::

    "chat.disableAIFeatures": true,
    "chat.agent.enabled": false

  the panel still appears in the beginning and must be manually closed.
  This is a known issue of `code-server`: https://github.com/coder/code-server/issues/754

.. _extensions_collabora:

Collabora
---------

| Collabora is a LibreOffice based office suite that allows users to create and edit documents, spreadsheets, and presentations directly in their browser.
| Once installed, the documents can be accessed via `Store > Documents`

.. _extensions_edk:

Extension Development Kit (EDK)
-------------------------------

Starting from v0.4.0, Kaapana provides an extension development environment where users can build extensions directly inside the platform.
EDK deploys a VS Code server environment for the development of container images and Helm charts, and a local registry where the built container images can be pushed to or pulled from.
Note that currently, EDK only includes ease-of-use scripts for workflow extensions, not for application extensions.
Once you install EDK, proceed to the VS Code server by using the first link next to the application name. There are a couple of scripts for building images, charts, or directly an entire extension. Please refer to the :code:`README.md` inside for more details.
To initialize the development environment, navigate to :code:`cd /kaapana/app` and run :code:`./init.sh` inside the terminal. This script builds all the Kaapana base images and pushes them to the local registry. Once it completes, you can check the images in the local registry by following the second link.
For convenience, the init script copies an example pyradiomics extractor DAG under the :code:`dag` folder. You can build this extension directly by running :code:`./build_extension.sh --dir /kaapana/app/dag/pyradiomics-feature-extractor`. After this command is successfully executed, the extension should be available on the Extensions page (make sure that you change the Version filter to "All" on the Extensions page).
This example DAG can be used as a template for building your own extensions. The easiest way to start modifying it is to change the script `processing-containers/pyradiomics-feature-extractor/files/extract_features.py` and rebuild it. This only changes the container that the operator :code:`PyradiomicsExtractorOperator` pulls, and the rest of the DAG stays the same.
Once you have a better understanding of this DAG, you can start adapting the DAG definition file or even add more operators and containers that they pull. In the end, you should be able to write and deploy your own custom workflow extensions directly inside EDK and test them easily on your platform.

.. _extensions_jupyterlab:

JupyterLab
-----------
`JupyterLab <https://jupyter.org/>`__ is an excellent tool to swiftly analyse data stored to the MinIO object store.
It comes preinstalled with a wide array of commonly used Python packages for data analysis.
While JupyterLab is great for exploratory data analysis, for more complex calculations, consider developing a dedicated :ref:`Workflow Extension <workflow_dev_guide>`.

You can launch multiple instances of JupyterLab simultaneously for different usecases.
Each instance has access to a directory inside the project bucket in MinIO.
You can specify this directory, when you launch a new instance in the :ref:`extensions view <extensions>`.
This directory is mounted directly into the JupyterLab instance as a FUSE filesystem (via `rclone mount <https://rclone.org/commands/rclone_mount/>`_),
so files are read from and written to MinIO on demand instead of being copied to the instance.

* Changes made in JupyterLab are visible in MinIO as soon as the file is written.
* Changes made directly in MinIO (e.g. by a workflow) become visible in JupyterLab after the directory cache expires (30 seconds).
* Only files currently being written are buffered locally; reads are streamed from MinIO. This keeps memory and disk usage independent of the bucket size, so even very large buckets can be accessed.
* Notebook checkpoints are stored locally in the instance and do not appear in MinIO.

.. _extensions_minio_sync:

MinIO Sync
----------

| The MinIO Sync application is used to constantly sync a host directory located directly on the server with a folder inside a MINIO bucket following a sync strategy.
| The following strategies are available:

* Bidirectional: Syncs files from the host to minio and back
* Host2Minio: Syncs files undirectional form host into minio
* Minio2Host: Syncs files undirectional from MINIO to the host

**Host directory on a separately mounted share.**
If the host directory lies on a network share that the host mounts itself (e.g. a Windows share), set *Required filesystem type* to the share's type, e.g. ``cifs`` (``nfs4`` for NFS).
Without it, a sync that starts while the share is not mounted writes into the local directory underneath the mount point; these files fill the local disk and are hidden once the share is mounted again.
With it, the sync refuses to start until the host directory is on that filesystem, and restarts when the share stops answering.
It resumes by itself once the share is back, after at most a few minutes (Kubernetes' restart back-off).

Two settings on the host help in addition:

* Make the empty mount point immutable while the share is unmounted (``sudo chattr +i <mount point>``), so nothing can write into it while the share is missing.
* Mount the share before Kubernetes starts at boot, e.g. with the fstab options ``_netdev,nofail,x-systemd.before=snap.microk8s.daemon-kubelite.service``.

.. _extensions_mitk_workbench:

MITK Workbench
--------------
The MITK Workbench is an instance of `MITK <https://www.mitk.org>`__ running in a container and available to users via Virtual Network Computing (VNC).
Multiple instances of MITK can be deployed simultaneously.
For each deployment a dedicated MinIO bucket is created, named after the respective MITK instance.
To import data into the running MITK container, upload your data to the `/input` directory within this MinIO bucket.
All data stored at this path of the MinIO bucket will be transferred to the `/input` directory of the MITK container.
If you wish to retrieve your results from the MITK application, ensure to save them to the `/output` directory within the MITK container.
Any data placed in this directory will be automatically transferred to the `/output` directory within the dedicated MinIO bucket.

| **Mount point:**  
| <slow_data_dir>/applications/mitk/<mitk-instance-name>/input
| <slow_data_dir>/applications/mitk/<mitk-instance-name>/output

.. _extensions_slicer_workbench:

Slicer Workbench
----------------
The Slicer workbench is an instance of `3D Slicer <https://slicer.org/>`__ running in a container and available to users via Virtual Network Computing (VNC).
Multiple instances of Slicer can be deployed simultaneously.
For each deployment a dedicated MinIO bucket is created, named after the respective Slicer instance.
To import data into the running Slicer container, upload your data to the `/input` directory within this MinIO bucket.
All data stored at this path of the MinIO bucket will be transferred to the `/input` directory of the Slicer container.
If you wish to retrieve your results from the Slicer application, ensure to save them to the `/output` directory within the Slicer container.
Any data placed in this directory will be automatically transferred to the `/output` directory within the dedicated MinIO bucket.

| **Mount point:**  
| <slow_data_dir>/applications/slicer/<slicer-instance-name>/input
| <slow_data_dir>/applications/slicer/<slicer-instance-name>/output

.. _extensions_tensorboard:

Tensorboard
-----------
`Tensorboard <https://www.tensorflow.org/tensorboard>`__ can be launched to analyse results generated during a training.
Multiple instances of Tensorboard can be deployed simultaneously.
For each deployment a dedicated MinIO bucket is created, named after the respective Tensorboard instance.
Data stored within this bucket are available to the Tensorboard application.

| **Mount point:**  
| <slow_data_dir>/applications/tensorboard/<tensorboard-instance-name>

.. _extensions_racoon_monitoring_dashboard:

RACOON Monitoring Dashboard
---------------------------

| The RACOON Monitoring Dashboard is a multi-installable application that provides visualization of monitoring metrics collected across RACOON nodes.
| It bundles a `Prometheus <https://prometheus.io/>`__ instance for metrics storage, a `Pushgateway <https://github.com/prometheus/pushgateway>`__ for receiving metrics, and a `Grafana <https://grafana.com/>`__ instance with a preconfigured RACOON dashboard for visualization.

| **Components:**
| - **Prometheus**: Scrapes and stores time-series monitoring metrics.
| - **Pushgateway**: Receives metrics pushed by the :ref:`RACOON Monitoring Metrics Extractor <extensions_racoon_monitoring_central_extractor>`.
| - **Grafana**: Provides a web-based dashboard for visualizing the collected metrics. A preconfigured RACOON dashboard is included.

| **Parameters:**
| - **Display Name**: A custom display name for the launched application instance.

| **Usage:**
| Install the extension from the Extensions page. Multiple instances can be launched simultaneously.
| The Grafana dashboard is accessible via the application link on the Extensions page.
| Metrics are typically fed into the dashboard by the :ref:`RACOON Monitoring Metrics Extractor <extensions_racoon_monitoring_central_extractor>`, which pushes data to the Pushgateway.


.. _extensions_new_registry:

New Registry
-------------

This extension can be used to access container images from custom registries.
The :ref:`Development Guide <workflow_extension_with_custom_registry>` explains detailed steps how to install a workflow extension from a custom registry.

Each instance of *New Registry* creates a registry-secret either in the *Service-Secret* scope for pulling images on a system level or in the *Project-Secret* scope in a single project for pulling processing-container images.
Therefore, you might have to install the same registry in multiple scopes.
You can select the scope when you launch the extension.

Configuration
**************

* **display_name:** Choose a unique and identifiable name for each instance of *New Registry*, e.g. REGISTRY-<project-name>-<registry-name> or REGISTRY-service-<registry-name>.
  Only use alphanumerical charackters and dots, dashes, and underscores.

* **secret_scope:** Defines the scope of the secret

    * Service-Secret: Install the secret for system-wide functionalities like installing a new workflow extension
    * Project-Secret: Install the secret in the selected project for pulling processing-containers

* **custom_registry_url:** This should be the absolute URL to the registry containing protocol and port: *<protocol>://<registry>:<port>/<repository>*

* **credentials_curstom_registry_username:** The username to access the registry

* **credentials_curstom_registry_password:** The password to access the registry

* **test_pull_image:** This is an optional configuration if you want to test, if the connection to the registry works.
  You can specify an image that will be pulled after launching the extensions, e.g. *<registry>:<port>/<repository>/<image>:<tag>*
  Don't specify the protocol here.

Installation errors
********************

Common reasons for installation errors are:

- You can only launch a single *New Registry* instance per registry in the *Service-Secret* scope.
- You can only launch a single *New Registry* instance per registry and project for the *Project-Secret* scope. 
- The display_name must only contain supported charackters.
