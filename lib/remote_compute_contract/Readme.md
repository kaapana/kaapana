# remote-compute-contract

The API between Kaapana and a remote-compute gateway, as Python models. Three components import it:

- `task_api.runners.RemoteRunner` in Airflow, which sends a workflow step to a gateway,
- the gateway in `services/remote-compute/remote-compute-gateway`, which runs the step on a cluster, and
- project-runtime, which packs and unpacks the step's channel data with the `archive` module.

It depends on `pydantic` only, so the gateway host needs no Kaapana, Kubernetes or Docker packages.
The API is **v0 and a draft**.

Modules:

- `models`: requests, responses and manifests, job states and error codes
- `validation`: checks a `JobSpec` against the `Capabilities` of a gateway
- `archive`: packs a directory into a tar archive and extracts one safely; absolute paths, `..`, links and
  device files are refused

Run the tests:

```bash
pip install -e "lib/remote_compute_contract[test]"
pytest lib/remote_compute_contract/tests
```
