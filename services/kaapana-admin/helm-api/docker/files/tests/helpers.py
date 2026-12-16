from pathlib import Path

CHART = Path(__file__).parent / "examples/jupyterlab/helm-chart-content/chart"
CHART_FILES = ["Chart.yaml", "templates", "templates/configmap.yaml", "values.yaml"]
# If this value were passed with --set, helm would split it at the comma and at the equals sign.
TRICKY_VALUE = "/a, b = c"
