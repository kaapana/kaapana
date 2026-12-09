# README.md

This utility contains an image together with a helm-chart.
Both can be used to download pretrained model weights during the build-process and during a workflow.

The image must be used as baseimage for another image.
The Dockerfile of the final image must contain the following lines

```bash
FROM local-only/base-model-installer:latest

ARG include_model_weights="false"
COPY files/model_lookup.json /model_lookup.json
RUN python3 -u /kaapana/app/provide_models.py --all=$include_model_weights
```

With `include_model_weights="true"` the build fails if a model archive cannot be downloaded.


## The model_lookup.json file

An example file can look like this

```json
{
  "Task1": {
    "models": ["3d_fullres"],
    "check_file": "provided",
    "download_link": "https://example.com/Task1.zip?download=1"
  },
  "Task2": {
    "models": ["3d_fullres"],
    "check_file": "provided",
    "download_link": "https://example.com/Task2.zip?download=1"
  }
}
```


The file `model_lookup.json` must satisfy the following JSON schema:

```json
{
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://example.com/task-schema.json",
    "title": "Download Model Weights Schema",
    "description": "Schema for mapping task names to model download metadata.",
    "type": "object",
    "additionalProperties": {
        "type": "object",
        "required": ["models", "check_file", "download_link"],
        "properties": {
            "id": {
            "type": "string",
            "pattern": "^[0-9]{3,}$",
            "description": "A numeric string identifying the task (e.g. '001')."
            },
            "models": {
            "type": "array",
            "minItems": 1,
            "description": "List of model types associated with the task."
            },
            "check_file": {
            "type": "string",
            "description": "Name of a marker file that the installer writes into <extraction-dir>/<model>/<task-id>/ once the archive is fully extracted. A model with this file is not extracted again. Must not be a file from the archive: that one exists while the extraction is still incomplete."
            },
            "download_link": {
            "type": "string",
            "format": "uri",
            "description": "HTTP or HTTPS URL to download the task dataset zip file. The archive is named <task-id>.zip and holds a top-level folder <task-id>."
            },
            "additionalProperties": false
        }
    }
}
```

## Using the helm chart

The helm chart can be added to `requirements.yaml` of another helm chart as
```yaml
- name: model_installer_chart
  version: 0.0.0
```

When the helm chart is installed it expects `.Values.global.task_ids` to be set.
Its Job extracts these models into the models volume. If one of them cannot be downloaded or extracted, the Job fails and the extension is not shown as ready.
For Kaapana extensions you can add `extension_params` to the `values.yaml` of your helm chart as
```yaml
extension_params:
    task_ids: 
        definition: "Multi-selectable nnunet versions used in different tasks"
        type: "list_multi"
        value: [
        ]
        default: [
        ]

```
When a user installs the extensions in the Extensions View he will be prompted to select a list of task_ids, that should be installed
The items in `extension_params.task_ids.values` and `extension_params.task_ids.default` must match with the object-names in the `model_lookup.json`


## Usage with an operator in a workflow
When you wanna use such an image as processing-container for an Airflow Operator, you have to set the enviroment variable `TASK_IDS` to a comma-separated list of task-ids that match with the objects names in the `model_lookup.json` file in the corresponding container image.
The container exits with an error if one of these models cannot be downloaded or extracted, so the task fails instead of the later task that needs the model. A task-id that is missing from `model_lookup.json` is only logged.