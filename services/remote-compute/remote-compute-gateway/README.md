# Remote compute gateway (experimental)

The gateway lets a Kaapana workflow step run on compute outside Kaapana, e.g. an HPC cluster. A step whose
`KaapanaTaskOperator` has a `remote_config` runs there when the run form sets `KAAPANA_RUN_REMOTE` to true for it,
and as a pod otherwise. Kaapana's `RemoteRunner` then uploads the step's input channels to the gateway, submits the
job, follows its state and log, and downloads the verified output channels.

The gateway is a small FastAPI service that runs **next to the cluster scheduler, outside Kaapana**, e.g. on its
own VM. It imports no Kaapana code; it shares only the API models in `lib/remote_compute_contract`.

Synthetic, non-sensitive data only until short-lived tokens and per-project checks are in place.

```
Airflow (KaapanaTaskOperator, RemoteRunner) --HTTPS/bearer token--> gateway --SchedulerProvider--> cluster scheduler
                                                                       │
                                                           data_dir: staging areas, SQLite job store, audit.log
```

- **Gateway** (`docker/files/app/service.py`): validation against profiles and approved images, idempotent submission,
  staging, walltime enforcement, manifests with checksums, an audit log, and job state that survives restarts.
  A job whose status nobody asked for within `lease_s` is canceled; Kaapana asks every few seconds while it waits.
- **Job checks**: a loop in the gateway checks all unfinished jobs with the cluster scheduler at most once every
  `status_interval_s`, in one provider call, and keeps a copy of each job's log. Kaapana's requests are answered
  from that stored state and never reach the cluster scheduler. The outputs of succeeded jobs are fetched by a loop
  of their own, so a long transfer delays neither these checks nor the expiry of leases.
- **Providers** (`docker/files/app/providers/`): `docker` runs jobs as local containers without network, `lsf` submits
  them to an LSF cluster, where Apptainer runs the image, also without network. Every provider implements
  `SchedulerProvider` and must pass `docker/files/tests/test_conformance.py`.

## Run it as a container (lsf provider)

The image `remote-compute-gateway` holds the gateway and `ssh`. It runs the lsf provider with `provider.lsf.ssh` set:
`bsub` and `apptainer` run on the submission host, not in the container. No chart uses the image, so a normal build
skips it; build and push it on its own:

```bash
kaapana-build -u <registry_user> -p <registry_password> --containers-to-build remote-compute-gateway
```

The container runs as uid 1000, reads its configuration from `/etc/remote-compute-gateway` and keeps its data in
`/var/lib/remote-compute-gateway`, the paths of the example configurations. On the VM:

```bash
sudo mkdir -p /etc/remote-compute-gateway/ssh
openssl rand -hex 32 | sudo tee /etc/remote-compute-gateway/token >/dev/null
# copy docker/gateway.lsf.example.yaml of this folder to /etc/remote-compute-gateway/gateway.yaml and edit it;
# create the SSH key and the TLS certificate as described below
sudo chown -R 1000:1000 /etc/remote-compute-gateway
sudo chmod 600 /etc/remote-compute-gateway/token /etc/remote-compute-gateway/tls.key \
  /etc/remote-compute-gateway/ssh/id_ed25519

docker login <registry>
docker run -d --name remote-compute-gateway --restart unless-stopped -p 8443:8080 \
  -v /etc/remote-compute-gateway:/etc/remote-compute-gateway:ro \
  -v remote-compute-gateway-data:/var/lib/remote-compute-gateway \
  -e SSL_CERTFILE=/etc/remote-compute-gateway/tls.crt -e SSL_KEYFILE=/etc/remote-compute-gateway/tls.key \
  <registry>/remote-compute-gateway:<version>
```

Check it: `curl --cacert /etc/remote-compute-gateway/tls.crt https://<gateway-ip>:8443/health`. The log:
`docker logs -f remote-compute-gateway`.

- The named volume starts out owned by uid 1000. A host folder in its place must belong to uid 1000.
- The job store is in the volume, so jobs survive a new container: `docker pull` the new version,
  `docker rm -f remote-compute-gateway` and run it again.
- For a first check without a certificate, use `-e ALLOW_HTTP=true` instead of the two `SSL_` variables.
- The image doesn't serve the docker provider, which starts containers itself; run that one from a checkout.

## Run it from a checkout (docker provider)

The docker provider starts jobs with `docker run` and bind-mounts the staging areas, so the gateway runs as a
normal process on its own VM and `data_dir` is a host path. Use a VM without other data: the jobs run there, and
Docker access is equivalent to root.

The VM needs only `lib/remote_compute_contract` and `services/remote-compute` of this repository, Docker, and
`python3-venv`. The same setup serves for development.

```bash
# on the VM, from the repository root
python3 -m venv ~/remote-compute-gateway-venv
~/remote-compute-gateway-venv/bin/pip install -e lib/remote_compute_contract \
  $(grep -v remote-compute-contract services/remote-compute/remote-compute-gateway/docker/files/requirements.txt)

sudo mkdir -p /etc/remote-compute-gateway /var/lib/remote-compute-gateway
sudo chown "$USER" /etc/remote-compute-gateway /var/lib/remote-compute-gateway
openssl rand -hex 32 > /etc/remote-compute-gateway/token && chmod 600 /etc/remote-compute-gateway/token
cp services/remote-compute/remote-compute-gateway/docker/gateway.example.yaml /etc/remote-compute-gateway/gateway.yaml
# edit backend_id, allowed_image_prefixes and profiles

cd services/remote-compute/remote-compute-gateway/docker/files
GATEWAY_CONFIG=/etc/remote-compute-gateway/gateway.yaml PORT=8080 ALLOW_HTTP=true \
  PATH="$HOME/remote-compute-gateway-venv/bin:$PATH" ./boot.sh
```

Check it: `curl http://<gateway-ip>:8080/health`.

Without TLS, `boot.sh` refuses to start unless `ALLOW_HTTP=true` is set. Kaapana sends its token with every
request, so use plain HTTP only for a first check or a local test gateway, and set up HTTPS (below) before Kaapana
connects.

The user running the gateway must be allowed to use Docker, and Docker must be logged in to the registry the images
come from. Containers run as the gateway's user and group, so the gateway can read and delete everything a job
writes; images that need root to write into their own folders fail. `provider.docker_user` (`<uid>` or
`<uid>:<gid>`) sets another user.

What a job gets from the docker provider:

- A missing image is pulled with `docker pull` before the job starts, with a timeout of its own (one hour), so a big
  image doesn't make the submission time out. The container then starts with `--pull never`.
- `--network none`, `--cap-drop ALL`, `no-new-privileges`, a PID limit, and the requested CPUs and memory.
- A step's `command` replaces the image's entrypoint (`--entrypoint`), as it does for a pod and under Apptainer.
  Without a `command`, the image's entrypoint and command run.
- Environment values go to a file `env` (readable by the gateway's user only) in the job's staging area and reach
  the container with `--env-file`, so they never appear on a command line. Values with line breaks are refused.

### HTTPS

With `SSL_CERTFILE` and `SSL_KEYFILE` set, `boot.sh` serves HTTPS, in the container as from a checkout. Without them it only starts, on plain HTTP, if
`ALLOW_HTTP=true` is set. The certificate must name the host Airflow connects to: the in-cluster name Kaapana gives
the gateway (see "Connect Kaapana" below), and the VM's IP for checks from outside the cluster. For a development
setup, a self-signed certificate is enough:

```bash
openssl req -x509 -newkey rsa:4096 -nodes -days 365 \
  -keyout /etc/remote-compute-gateway/tls.key -out /etc/remote-compute-gateway/tls.crt \
  -subj "/CN=remote-compute-gateway" \
  -addext "subjectAltName=DNS:remote-compute-gateway.services.svc,IP:<gateway-ip>"
chmod 600 /etc/remote-compute-gateway/tls.key

GATEWAY_CONFIG=/etc/remote-compute-gateway/gateway.yaml PORT=8443 \
  SSL_CERTFILE=/etc/remote-compute-gateway/tls.crt SSL_KEYFILE=/etc/remote-compute-gateway/tls.key \
  PATH="$HOME/remote-compute-gateway-venv/bin:$PATH" ./boot.sh
```

Check it: `curl --cacert /etc/remote-compute-gateway/tls.crt https://<gateway-ip>:8443/health`.

Kaapana then needs the certificate, or the CA that signed it, as the backend's `ca_file`. Without `ca_file`, the
system's trusted CAs are used, which is right for a certificate from the institution's CA.

### Containers on another machine (SSH)

With `provider.docker_ssh` set, the docker provider runs every `docker` command on that machine over SSH instead
of on the gateway host. The machine needs Docker, a user that may use it, and a login to the registry the images
come from. The gateway uses its own key, and the machine's host key must already be in `known_hosts_file`.

```yaml
provider:
  type: docker
  docker_ssh:
    host: worker.example
    user: remote-compute
    key_file: /etc/remote-compute-gateway/ssh/id_ed25519
    known_hosts_file: /etc/remote-compute-gateway/ssh/known_hosts
```

```bash
ssh-keygen -t ed25519 -N "" -f /etc/remote-compute-gateway/ssh/id_ed25519
ssh-keyscan -t ed25519 <worker> > /etc/remote-compute-gateway/ssh/known_hosts
# on the worker: add id_ed25519.pub to ~/.ssh/authorized_keys of the user
```

The staging areas stay on the gateway host, so over SSH jobs with channels are refused, and environment values are
passed as `--env NAME=value`: they appear on the `ssh` and `docker` command lines on both machines. Docker access on
the worker is equivalent to root there: use a machine without sensitive data, and a key that is only used by the
gateway.

## Configuration

`gateway.yaml` (see `docker/gateway.example.yaml` and `docker/gateway.lsf.example.yaml`):

- `backend_id`: the name of this gateway in Kaapana's list of backends and in a step's `remote_config`.
- `token_file`: the bearer token Kaapana sends; readable by the gateway user only.
- `data_dir`: staging areas, job database, job logs and audit log. A host path, because the docker provider
  bind-mounts the staging areas into the job containers. The gateway makes it readable by its own user only.
- `allowed_image_prefixes`: repositories, or paths of repositories, whose images may run.
- `profiles`: what a step may ask for. A profile's `max` is the most a step may get; its optional `default` fills
  in what a workflow leaves open. Kaapana takes memory and CPUs from the step's `processing-container.json` (the
  limit, else the request), everything else from the profile's `default`, and without one 1 CPU, 2048 MiB, 3600 s
  and no GPU. The step log shows the result. `default` must fit within `max`, or the gateway doesn't start.
- `limits.max_input_bytes`: the most all input channels of one job may hold together.
- `limits.max_log_bytes`: the largest log chunk one request returns, and how much new log output the gateway reads
  per job and check. It doesn't limit a log's total size; that is `max_job_log_bytes`.
- `max_job_log_bytes`: the gateway's copy of a job's log stops there with a note, default 100 MiB.
- `staging_retention_s`: how long a staging area Kaapana never deleted is kept before the gateway removes it.
- `lease_s`: jobs whose status Kaapana hasn't asked for this long are canceled; `null` disables it. The lease
  starts when the submission, including the transfer of the inputs, has ended.
- `status_interval_s`: how often the gateway checks its jobs with the cluster scheduler, default 60. With the lsf
  provider, each check is one SSH login with one `bjobs` call for all unfinished jobs and, if jobs are running, one
  more login that reads their new log output, so the load on the cluster doesn't grow with the number of jobs.
  Kaapana sees state changes and log output up to this much later.
- `provider`: `type: docker` or `type: lsf`, with the settings of that provider.

Deleting a staging area, which Kaapana does once it has the outputs, also deletes the job's record and log copy;
the audit log keeps the job's history.

## Run it against LSF (lsf provider)

The lsf provider submits every job with `bsub` and runs its image with Apptainer on a compute node. It runs its
commands either on a submission host or, with `provider.lsf.ssh`, over SSH from the gateway VM, so the gateway
itself needs no open port on the cluster. The container only supports SSH. `docker/gateway.lsf.example.yaml` shows all settings:

```yaml
provider:
  type: lsf
  lsf:
    queues: # profile -> LSF queue; every profile needs one
      cpu-default: short
      gpu-default: gpu
    job_root: /home/remote-compute/jobs
    profile_script: /opt/lsf/conf/profile.lsf
    apptainer_cache_dir: /project/remote-compute/apptainer-cache
    ssh:
      host: submission-host.example
      user: remote-compute
      key_file: /etc/remote-compute-gateway/ssh/id_ed25519
      known_hosts_file: /etc/remote-compute-gateway/ssh/known_hosts
```

- `job_root`: one folder per job, on storage the compute nodes can read and write, e.g. the user's home or a project
  folder. It holds `env` (readable by the user only), `job.sh`, `output.log`, `exit_code`, `lsf.out` and the job's
  `inputs/` and `outputs/`. The folder is removed when Kaapana deletes the staging area, which it does when the
  step ends, whether the job succeeded or failed; the job's log stays in the step's Airflow log. Staging areas
  Kaapana doesn't delete, e.g. after a crash of Airflow, are removed after `staging_retention_s`.
- `apptainer_cache_dir`: where Apptainer keeps the images it downloads, and `job.sh` the converted images
  (`sif/<digest>.sif`), on storage the compute nodes can write. Without it, both land in `~/.apptainer/` and count
  against the home quota; a big image can fill it. Neither is cleaned on its own.
- `profile_script`: optional, sourced before every command, e.g. `/opt/lsf/conf/profile.lsf`. A single command over
  SSH doesn't load the LSF environment of a login shell, so set it unless `bsub` is on the PATH anyway. If the file
  is missing, every command fails and `/health` reports the provider as unreachable.
- `max_output_bytes`, `transfer_timeout_s`: limits for copying a job's folder to the cluster and its outputs back.
- `writable_tmpfs`: `true` by default. Apptainer's image is read-only, Docker's is not, and some tools write next
  to themselves. `--writable-tmpfs` gives the container a writable layer in memory that is dropped with the job, as
  under Docker. Results still go to the output channels.
- `isolate_network`: `true` by default, see below. Set it to `false` only for images that really need the network,
  because their jobs can then send the data they get anywhere the compute node can reach.

What a job gets:

- `bsub -q <queue> -n <cpus> -W <minutes> -R "rusage[mem=<GB>G] span[hosts=1]"`, with memory and walltime rounded
  up. Many clusters require a memory reservation; `span[hosts=1]` keeps all CPUs on one host, because the job runs
  one container.
- The first job of an image converts it once to `sif/<digest>.sif` with `apptainer build`, with `mksquashfs`
  limited to half the job's memory and to its CPUs, so the conversion of a big image fits into the job's limits.
  Later jobs of the same image use that file. The conversion counts against the first job's run time.
- `apptainer exec --containall --cleanenv --net --network none` with only the job's channels bound: the container
  sees neither the user's home nor the gateway's environment, and has no network but loopback. Apptainer allows this
  without root unless the cluster's configuration forbids it; check with
  `apptainer exec --containall --net --network none docker://<image> true`. Apptainer ignores the image's `WORKDIR`,
  so the command starts in `runtime.workdir` (`--pwd`), which Kaapana reads from the image when it pins the digest.
  Its environment comes from the `env` file, so values never appear on a command line or in `bjobs -l`.
- A step with `gpus: N` adds `-gpu "num=N"` to `bsub` and `--nv` to Apptainer. LSF picks the GPUs and sets
  `CUDA_VISIBLE_DEVICES`, which `job.sh` passes into the container. Which GPUs a profile can get is the queue's
  business: give GPU profiles a GPU queue and `max.gpus` above 0.
- Inputs travel with the job as one tar stream; outputs come back the same way when the job has succeeded, and are
  checked like uploads (no links, no paths outside the channel).
- If `bsub` may have run but its answer got lost, e.g. because the SSH connection broke, the gateway kills every job
  of that name (`bkill -J <name> 0`) and removes its folder, and tries again when the staging area is deleted.
  A submission cut off by a restart of the gateway is cleaned up the same way by the next housekeeping, and its job
  fails.
- A job that LSF no longer knows and that left no `exit_code` file fails with `provider_error`.

The user the gateway connects as needs a login to the registry the images come from, once:
`apptainer registry login --username <user> docker://<registry>`. Use a functional user with access to `job_root`
and the queues only, not a personal account.

### Job states from the DKFZ cluster monitor (optional)

This is specific to the DKFZ cluster and off by default: without `provider.lsf.monitor` the gateway asks LSF with
`bjobs`. With it, the gateway reads the state of waiting and running jobs from the read-only DKFZ cluster-monitor
API instead:

```yaml
provider:
  lsf:
    monitor:
      url: https://cluster-monitor.sci-cloud.dkfz.de/api/v1
      token_file: /etc/remote-compute-gateway/cluster-monitor-key # readable by the gateway's user only
      max_age_s: 300
      queues: # required: the monitor's job lists and the LSF queues each covers
        cpu: [short, medium, long, verylong, highmem]
        gpu: [gpu, gpu-pro]
```

- Every status check asks `/cpu/jobs` and `/gpu/jobs` once for all jobs named `kc-…`, only for the lists that
  cover a queue the profiles use. If none does, the gateway logs a warning at start and always asks LSF.
  A waiting GPU job shows the monitor's start estimate in its detail.
- Finished jobs still go to LSF over SSH, because the exit code comes from the job's `exit_code` file.
- LSF is asked instead whenever the monitor fails, its data is older than `max_age_s`, it doesn't list a job or the
  job's queue isn't one it tracks. A missing `token_file` stops the gateway's start.
- The monitor only shows the jobs of the key's owner: use the key of the user the gateway connects as. New log lines
  are still read over SSH while a job runs.

## Connect Kaapana

Kaapana's side is described in the Kaapana documentation, in
[Remote compute](../../../docs/source/user_guide/system/experimental/remote_compute.rst): the NetworkPolicy that
lets Airflow reach the gateway, an in-cluster Service for the gateway (a bare IP isn't in Airflow's `no_proxy` and
would go through the egress proxy), the Secret `remote-compute-backends` with the backends, their tokens and CA
files, and how a workflow step uses `remote_config` and the run-form switch `KAAPANA_RUN_REMOTE`.

## Tests

From the repository root:

```bash
pip install -r services/remote-compute/remote-compute-gateway/docker/files/tests/requirements.txt \
  lib/remote_compute_contract lib/kaapana_containers lib/task_api
pytest services/remote-compute/remote-compute-gateway/docker/files/tests
```

`docker/files/tests/test_kaapana_client.py` also runs Kaapana's `RemoteRunner` against this gateway when `task_api` is
installed, and is skipped otherwise. The conformance tests run against a real Docker daemon when
`REMOTE_COMPUTE_DOCKER_TEST_IMAGE` names an image pinned by digest, e.g. busybox. The lsf provider is tested against
`docker/files/tests/fake_lsf.py`, which stands in for `bsub`, `bjobs`, `bkill`, `bqueues` and `apptainer` and really runs
the jobs, both directly and through the SSH command line with a local shell in place of the remote one. The other
gateway tests use `docker/files/tests/fake_provider.py`, a provider that runs a small program in the test process.

## Not yet done

- Short-lived tokens: the bearer token is static. Use HTTPS (see above) for anything but local tests.
- Mutual TLS, so the gateway also checks that the caller is Airflow.
- Per-project authorization: the Kaapana project id is recorded in the audit log but not yet checked.
- Channels for the docker provider over SSH (the lsf provider copies them).
- Reusing one SSH connection (`ControlMaster`): the lsf provider opens one connection per command.
