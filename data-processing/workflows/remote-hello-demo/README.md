# Remote hello demo (experimental)

The smallest workflow that runs a step on a remote compute backend. Its only task, `hello`, prints a few
lines, waits and exits; it has no input or output channels, so no data leaves Kaapana. The job's log shows
up in the Airflow task log.

How the step goes remote:

- `workflow_definition.py` gives the `KaapanaTaskOperator` a
  `remote_config=RemoteExecutionConfig(backend_id="hpc", ...)` with the backend, profile and resources.
- `workflow.json` adds the run-form switch `KAAPANA_RUN_REMOTE` for the task, on by default. Switched off,
  the same step runs as a pod in Kaapana.

Any other workflow step can go remote the same way.

Parameters in the run form:

- `SLEEP_SECONDS`: how long the task runs (a large value to test cancelling).
- `EXIT_CODE`: anything but `0` makes the task fail.
- `KAAPANA_RUN_REMOTE`: run on the backend `hpc` (default) or as a pod in Kaapana.

The image is built from `python:3.12-slim` instead of `local-only/base-python-cpu`, so the remote machine
pulls and converts tens of megabytes instead of several gigabytes.

The demo is packaged as an extension (see "Packaging and Publishing Extensions" in the docs). A full
platform build publishes it and builds its image. To publish it by hand:

```bash
pip install ./lib/kaapana_containers ./lib/kaapana_extensions
extensionctl login --registry https://<registry> --repo <repo>/extensions --user <user> --password <token>
extensionctl build data-processing/workflows/remote-hello-demo/remote-hello-demo-extension --push
```

Then install it from the Catalog of the Extension Manager. Increase `version` in `extension_manifest.json`
whenever the extension's content changes.

Requirements:

1. A remote-compute gateway with `backend_id: hpc`, reachable from Airflow (its address in
   `REMOTE_COMPUTE_EGRESS_CIDRS` of `kaapanactl.sh`), and its entry in the Secret `remote-compute-backends`:
   see `services/remote-compute/remote-compute-gateway/README.md`.
2. The gateway's `allowed_image_prefixes` must cover the registry of the `remote-hello` image.
3. The `remote-hello` image pushed to the registry the platform pulls from (the operator pins it by
   digest), and the machine that runs the container must be able to pull it.
