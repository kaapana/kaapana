DEPLOY_REQUEST = {
    "application_id": "jupyterlab",
    "version": "4.3.0",
    "name": "jonas-notebook-2",
    "placement": {"scope": "project", "project_id": "0b1e8f0a-5c1d-4f6e-9a57-3d2c8e4b7a11", "deployed_for": "jonas"},
    "parameters": {"dataFolder": "cohort-a", "memory": 16},
    "origin": {"type": "user"},
}

HELM_CHART_CONTENT = {
    "name": "jupyterlab",
    "version": "4.3.0",
    "display_name": "JupyterLab",
    "description": "Notebooks and a terminal for analysing the data of your project in Python.",
    "multi_deployable": True,
    "parameters": [
        {
            "key": "dataFolder",
            "label": "Project data folder",
            "type": "string",
            "default": "/",
            "required": True,
            "chart_value": "data.projectFolder",
        },
        {
            "key": "memory",
            "label": "Memory (GiB)",
            "type": "integer",
            "default": 8,
            "minimum": 2,
            "maximum": 64,
            "chart_value": "resources.limits.memory",
        },
    ],
}
