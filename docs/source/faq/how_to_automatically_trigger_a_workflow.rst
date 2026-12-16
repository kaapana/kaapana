How to automatically trigger a workflow
***************************************

It is possible to create a dag that automatically triggers other dags. 
We use this functionality when processing incoming dicom files.
But there are many more possible usecases.
Take a look at the :ref:`operators` for implementation details.

LocalAutoTriggerOperator
---------------------------------
The LocalAutoTriggerOperator scans the directory :code:`/home/kaapana/workflows/dags` for files with the extension :code:`*trigger_rule.json`, e.g. :code:`dag_service_extract_metadata_trigger_rule.json`.

Example:

.. code-block:: python
   :caption: dag_service_extract_metadata_trigger_rule.json

   [
    {
        "search_tags": {},
        "dag_ids": {
            "service-extract-metadata": {
                "fetch_method": "copy",
                "single_execution" : false
            }
        }
    }
   ]  

* Specify specifc DICOM tags as search_tags if desired
* Define the dag id to trigger (<dag id to trigger>)
* Set the fetch_method (e.g. copy data from current dag), else the data will be pulled from the packages
* If it is a batch, to trigger the workflow in single or batch mode.

Rules for imported data
^^^^^^^^^^^^^^^^^^^^^^^
By default, a rule is applied while the data is still being imported.
A workflow that loads its data with the *GetInputOperator* would not find it yet.
With :code:`after_import` the rule is applied once the series is stored in the PACS and in the metadata index and belongs to its project:

.. code-block:: python
   :caption: dag_my_workflow_trigger_rule.json

   [
    {
        "search_tags": {"0x0008,0x0060": "CT,MR"},
        "after_import": true,
        "projects": ["<project id>"],
        "dag_ids": {
            "my-workflow": {
                "single_execution" : true,
                "workflow_form": {}
            }
        }
    }
   ]

* :code:`after_import` (default: false): apply the rule after the import. The workflow gets the series by its UID, so :code:`fetch_method` is ignored.
* :code:`projects` (optional): ids of the projects whose data starts the workflow. Without it, data of every project does.
* :code:`workflow_form`: the values that a user would enter when starting the workflow.

The workflow runs in the project of the series, and it is started only if this project is allowed to run it.
The import removes the clinical trial tags that name the data set and the project, such as (0012,0020), from the files.
Do not use them in the :code:`search_tags` of such a rule: a tag that a file does not have is no condition.

LocalDagTriggerOperator
---------------------------------
To trigger a single workflow the operator *LocalDagTriggerOperator* with all it's defined paramenters can be used.