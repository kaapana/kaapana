.. _experimental_remote_compute:

Remote Compute
^^^^^^^^^^^^^^

.. warning::

   Experimental and not yet the default. Use it with synthetic, non-sensitive data only, until the gateway
   has short-lived tokens and checks per project which data a request may access.

Remote compute runs single steps of a workflow on an external compute cluster, e.g. an HPC cluster with LSF,
instead of as a pod in Kaapana. Use it for steps that need more CPUs, memory or GPUs than the Kaapana
server has. The rest of the workflow still runs in Kaapana, and the step reads and writes its data channels
as it does in a pod.

What runs where
***************

- The **Airflow scheduler** decides per run whether a step runs remotely. ``RemoteRunner`` from the
  :ref:`Task API <experimental_task_api>` then sends the step to a gateway and waits for it.
- **project-runtime** in the project namespace packs the step's input channels as tar archives and unpacks
  its outputs. Besides the step's own pods, it is the only Kaapana component that mounts the project's
  workflow-data volume.
- The **remote-compute gateway** (`services/remote-compute/remote-compute-gateway <https://codebase.helmholtz.cloud/kaapana/kaapana/-/tree/develop/services/remote-compute/remote-compute-gateway>`_) runs on a VM outside
  Kaapana, next to the cluster. It accepts requests over HTTPS with a bearer token, checks the image and
  resources against its profiles and submits the job.
- The **cluster** runs the image with Apptainer under LSF, or the gateway runs it with Docker on its own
  machine. The job has no network access.

Outputs come back the same way. Airflow checks every file against the SHA-256 checksums that the gateway
reports before it writes the outputs into the channel.

Where the data of a remote step passes
**************************************

Project data stays in the project's volume while a step runs as a pod. A remote step makes copies, outside the
project:

- **Airflow's workflow volume** in the services namespace: Airflow writes the tar archives of the input and
  output channels to the folder ``.remote-staging`` in the run's folder. Airflow deletes them when the step ends.
  If the scheduler or the task is killed before that, they stay on the volume; delete the ``.remote-staging``
  folders of runs that ended that way by hand.
- **The gateway's data directory**: the staged inputs and outputs, until Kaapana deletes the staging area when
  the step ends, or after ``staging_retention_s`` if it never does.
- **The cluster**: the job's folder in ``job_root``, deleted together with the staging area.

Enabling it on a platform
*************************

Set up the gateway first, as described in its `README <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/develop/services/remote-compute/remote-compute-gateway/README.md>`_.
Then connect the platform to it:

1. The services namespace only allows traffic to addresses inside the cluster. List the gateway in the
   ``kaapanactl.sh`` configuration and redeploy:

   .. code-block:: bash

      REMOTE_COMPUTE_EGRESS_CIDRS="10.20.30.40/32"
      REMOTE_COMPUTE_EGRESS_PORT="8443"

   This allows the Airflow scheduler, and only it, to reach these addresses on this port. The scheduler
   runs the Python code of every workflow, so list only the gateways: prefixes shorter than ``/24`` are
   refused.

2. Give the gateway a name inside the cluster: a Service without selector and an Endpoints object with the
   gateway's IP address and port, e.g. both named ``remote-compute-gateway`` in the services namespace (see
   the gateway README for an example). Airflow's ``no_proxy`` covers names that end in ``.svc``, so the
   scheduler connects to the gateway directly, which is what the NetworkPolicy of step 1 allows. A URL with
   any other host name goes through the platform's HTTP proxy, which then has to reach the gateway itself.
   The gateway's TLS certificate must name the host of the URL.

3. Create the Secret ``remote-compute-backends`` in the services namespace and restart the scheduler. The
   scheduler mounts it at ``/kaapana/mounted/remote-compute``, and ``RemoteRunner`` reads
   ``backends.yaml`` from there:

   .. code-block:: yaml

      backends:
        hpc:
          url: https://remote-compute-gateway.services.svc:8443
          token_file: /kaapana/mounted/remote-compute/hpc.token
          ca_file: /kaapana/mounted/remote-compute/hpc-ca.crt
          poll_interval_s: 30

   .. code-block:: bash

      kubectl -n services create secret generic remote-compute-backends \
        --from-file=backends.yaml --from-file=hpc.token --from-file=hpc-ca.crt
      kubectl -n services rollout restart deployment airflow-scheduler

   ``hpc.token`` is a copy of the gateway's token, ``hpc-ca.crt`` of its TLS certificate or the CA that
   signed it; without ``ca_file`` the system's trusted CAs are used. The key under
   ``backends`` is the backend id; it must match ``backend_id`` in the gateway's configuration and in the
   workflows. ``RemoteRunner`` refuses ``http://`` URLs, since the token goes with every request.
   ``poll_interval_s`` sets how often Airflow asks the gateway for status and logs (default 5 seconds).
   ``KAAPANA_REMOTE_COMPUTE_BACKENDS`` in the scheduler's environment overrides the path of the file.

Using it in a workflow
**********************

Give the step a ``remote_config`` on its ``KaapanaTaskOperator``:

.. code-block:: python

   from task_api.processing_container.task_models import RemoteExecutionConfig

   register = KaapanaTaskOperator(
       task_id="register_images",
       ...,
       remote_config=RemoteExecutionConfig(backend_id="hpc", profile="cpu-default"),
   )

``RemoteExecutionConfig`` names a backend and one of the gateway's profiles, never a URL, credential or
queue. Resources that it leaves open are filled in from the task template's resources, then from the
profile's default on the gateway.

The run form decides whether the step runs remotely. Add a ``bool`` parameter for the step to
``workflow.json``:

.. code-block:: json

   {
     "task_title": "register_images",
     "env_variable_name": "KAAPANA_RUN_REMOTE",
     "ui_form": {"type": "bool", "title": "Run registration on a remote compute backend", "default": false}
   }

When the form sets it to true, the step runs on the backend, otherwise as a pod. Examples:

- ``registration-workflow``: the step ``register_images`` has this switch.
- ``remote-hello-demo``: a step without data that only writes to its log, with the switch on by default, to test a
  new gateway.

The step's log in Airflow shows the job's log and each change of its state on the cluster, e.g. why it
still waits in the queue.

Current limits
**************

- Synthetic, non-sensitive data only: the gateway's token does not expire and the gateway does not yet
  check which project a request comes from.
- A remote step holds an Airflow task slot until its job has finished, also while the job waits in the
  cluster's queue.
- The data is copied twice before it reaches the cluster: into a scratch directory of Airflow and into the
  data directory of the gateway. The same holds for the outputs on their way back.
- A run on a remote backend gets an Airflow ``execution_timeout`` that covers the time in the queue, the data
  transfers and the job's run time, one day if the run time is left open. A run of the same step as a pod keeps
  the usual 90 minutes. Set ``execution_timeout`` on the operator to use one limit for both.

More details
************

- `Setting up a gateway <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/develop/services/remote-compute/remote-compute-gateway/README.md>`_ (container or Docker provider, LSF provider, HTTPS, token)
- `The API between Airflow and the gateway <https://codebase.helmholtz.cloud/kaapana/kaapana/-/blob/develop/lib/remote_compute_contract/Readme.md>`_
