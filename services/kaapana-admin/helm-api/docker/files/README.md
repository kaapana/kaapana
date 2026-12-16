# Helm API

The Helm API registers Helm charts and installs them as Helm releases in a Kaapana project.

## Development

### Run locally

From `services/kaapana-admin/helm-api/docker/`:

- Check that `local-only/base-python-cpu:latest` exists locally (`docker image ls | grep local-only/base-python-cpu`).
- Build the image:
  ```bash
  docker compose build
  ```
- Start the API and Postgres:
  ```bash
  docker compose up
  ```
  This starts the API on `http://localhost:8080` and Postgres on `127.0.0.1:5432` (user, password, and database are all `helmapi`).

### Tests

Run tests from `docker/files/` in a virtual environment built from `tests/requirements.txt`:

```bash
python3 -m venv ~/.venvs/helm-api-tests
~/.venvs/helm-api-tests/bin/pip install -r tests/requirements.txt
source ~/.venvs/helm-api-tests/bin/activate
python -m pytest tests
```

Out of the box, the test suite runs without Postgres, Helm, or a cluster. Four integration test files opt in when their prerequisites are available:

- **Helm binary** (`tests/integration/test_helm_binary.py`): runs automatically when `helm` is on `PATH` (no cluster needed).
- **PostgreSQL** (`tests/integration/test_postgres.py`): runs when `HELM_API_TEST_DATABASE_URL` is set. Each test creates and drops its own schema, so you can point it at the compose database without touching the API's data:
  ```bash
  HELM_API_TEST_DATABASE_URL=postgresql+asyncpg://helmapi:helmapi@127.0.0.1:5432/helmapi python -m pytest tests
  ```
- **Cluster** (`tests/integration/test_helm_on_a_cluster.py` and `tests/integration/test_helm_failure_reasons.py`): needs `helm`, a kubeconfig, and `HELM_API_TEST_NAMESPACE` pointing to an existing namespace. The second file checks that the module recognises why helm refuses a call. For both files, the account also needs the right to act as another user. For the second file, it also needs the right to create quotas, jobs and pods in the namespace. The tests uninstall their own releases; create a temporary namespace and delete it afterwards:
  ```bash
  kubectl create namespace helm-api-test
  HELM_API_TEST_NAMESPACE=helm-api-test python -m pytest tests
  kubectl delete namespace helm-api-test
  ```

### Command-line tool

The `app.helm` module has a CLI for calling it directly from the terminal. Run it from `docker/files/` using an environment with `requirements.txt` installed (not `tests/requirements.txt`, which does not include `typer`):

```bash
python -m app.helm.cli --help
python -m app.helm.cli install demo tests/examples/jupyterlab/helm-chart-content/chart <namespace> --values values.yaml
```

Available commands are `install`, `upgrade`, `dry-run`, `lint`, `uninstall`, and `status`. Each command logs the exact `helm` command line and prints the result as JSON.
