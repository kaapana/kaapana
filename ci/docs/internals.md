# How the Kaapana CI works

What the pipeline is made of, how the pieces hand work to each other, and what
to touch when you extend it.

Starting a run and configuring one: [ci/README.md](../README.md).

Running jobs
or the deployment on your own machine: [local-ci.md](local-ci.md).

## Anatomy of a run

Test the code → build the platform images → deploy them on a fresh throwaway VM
→ test that live deployment → delete the VM.

| Stage             | Jobs                                                                                                                                                         | Runs on                                  | Duration                            |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------- | ----------------------------------- |
| `preflight`       | `preflight_variables`, `preflight_target`, `build_ci_image`                                                                                                  | tests / build runner                     | seconds                             |
| `unittest`        | the service matrix, the library and UI suites, docs build, lint                                                                                              | tests runner                             | minutes                             |
| `build`           | `build_packages`, `build_extensions`                                                                                                                         | build runner                             | hours (much less with a warm cache) |
| `security`        | `security_scan`                                                                                                                                              | security runner                          | hours                               |
| `deploy`          | `prepare_deployment` → `server_installation` → `platform_deployment`                                                                                         | deploy runner, ansible over SSH          | ~1 h                                |
| `integrationtest` | `setup_integration_tests`, `scan_ports`, `first_login`, `install_extensions`, `send_data`, `run_workflows`, `run_extension_workflows`, `playwright_ui_tests` | deploy runner, against the live platform | 1–3 h                               |
| `maintenance`     | `sweep_deployment_vms`, only with `exec_vm_sweep`                                                                                                            | deploy runner                            | minutes                             |
| `clean`           | `destroy_deployment`, `if_ci_failing`                                                                                                                        | deploy runner                            | minutes                             |

Three properties the design leans on:

- **Every job runs in a fresh container.** Nothing persists on the machines;
  credentials arrive as File-type CI variables and die with the job.
- **The registry is the only handoff between build, deploy and security scans.**
  All three derive the same tag from `git describe`, and all three read
  `--latest` out of `CI_EXEC_BUILD_ARGUMENTS`.
- **The deployment VM is disposable.** `destroy_deployment` deletes it even after a
  failure — except a deploy target given by FQDN, which is never destroyed.

## Configuration layout

[`.gitlab-ci.yml`](../../.gitlab-ci.yml) holds:

1. `spec:inputs` — the stage toggles and runner tags: type, default, description
2. `workflow:rules` — which pipelines exist at all
3. global `variables:` — registries, proxy, deployment defaults, `CI_IMAGES_TAG`,
   and the two `kaapana-build` argument strings
4. the `include:` list, which passes inputs down per stage file

Each stage file under [`ci/pipeline/`](../pipeline/) declares its own
`spec:inputs` and reads them as `$[[ inputs.name ]]`. That is a compile-time
substitution, not a variable: it resolves when the pipeline is created, so it
works in `rules:` and `tags:`, where a variable would not.

## Stage by stage

Every stage file opens with a header stating what the stage takes in and hands
out. An MR that adds a dependency between stages extends that header.

### preflight

`preflight_variables` runs on every pipeline and fails in seconds naming what
is missing. It checks only what the _enabled_ stages need, and prints variable
names, never values.
Beyond emptiness it catches:

- `CI_REGISTRY_USER` equal to `gitlab-ci-token` — the project variable was
  deleted and jobs silently got GitLab's predefined value
- a `DOCKER_AUTH_CONFIG` with no entry for the `CI_REGISTRY_URL` host
- a `DOCKER_IO_CONFIG` that is not a File-type variable, or whose file is not
  a JSON object of users to tokens. The check is
  `select_docker_io_credential.py --check`, the same rules the jobs use
- a release tag pipeline without the `RELEASE_REGISTRY_*` triple
- `DEPLOYMENT_INSTANCE_FQDN` over 57 characters — `dcmsend` rejects longer
  peerhosts, and `prepare_deployment` would only notice after the build
- deploy enabled without `DEPLOYMENT_INSTANCE_SSH_KEY`, or without
  `HARVESTER_KUBECONFIG` when a VM has to be provisioned

`preflight_target` runs only when a target is given by FQDN It runs
[`target_readiness.yaml`](../ci-code/deploy/target_readiness.yaml) over SSH,
read-only and without sudo. It runs on the deploy runner, because that runner
can reach the target. `after_script` prints the check table, so it appears even
when the playbook failed; there is no artifact.

`build_ci_image` rebuilds `ci-base` on change. Restricted to MR and `develop` push pipelines.

### unittest

Around twenty jobs extending `.test_template`: `python:3.12`, a **5-minute
timeout**, and a shared pip cache (`key: pip-test-jobs`).

`build_documentation` uploads the built HTML and its log. `check_readthedocs`
runs only on scheduled `develop` pipelines.

`format`, `validate` and `lint` are matrices over `LINTER` on `ci-base`. Each entry runs
`ci/ci-code/lint/${LINTER}_lint.sh <job>`: `format` fails on formatting drift, `validate` on
the blocking rulesets, and `lint` only publishes its Code Quality report.

### build

Two jobs, each up to 8 hours (`timeout` **and** `RUNNER_SCRIPT_TIMEOUT`, which
the runner enforces separately):

- `build_packages` runs `kaapana-build --build-scope core`: all charts and every
  image a deployment needs, including preinstalled extensions. A failure stops
  the pipeline.
- `build_extensions` runs `--build-scope extensions --keep-going`: the images of
  the installable extensions. It builds the remaining images after one failed. A
  failure is a warning, and only fails the pipeline of a release tag.

Base images that both need are part of both scopes, the second build takes them
from the cache. **A failed `build_extensions` does not trigger `if_ci_failing`.**

The job lists the extensions with a missing image in `build/extensions_not_built.txt`.
Their install and workflow jobs then stop with exit code 77 before any test, which
GitLab shows as a warning. If the build dies before it writes the list, this applies
to all extensions.

**Merge requests skip the extensions unless they matter.** `build_extensions`,
`install_extensions` and `run_extension_workflows` run in an MR pipeline when:

- the MR has the label `Extension`. A failed image then fails the pipeline, except for the
  extensions in `TOLERATED_EXTENSIONS` of `build_extensions`
- or a file in `.extension_sources` ([build.yml](../pipeline/build.yml)) changed
- or, for the build only, the MR has the label `Security`, because the scan
  covers all images

Every other pipeline runs them: pushes to `develop` and release branches,
schedules, release tags and manual runs. A label added later takes effect with the
next pipeline. Without the build, the deployed platform still lists the
extensions, but their images do not exist for that commit. The operators in
`data-processing/kaapana-plugin` are not in the list, so set the label when a
change there can affect an extension.

Both extend `.build_cli_env`, shared with `security_scan`: `ci-base`,
`environment: name: $REGISTRY_ENV` for the registry credentials, a full clone
with tags (`GIT_STRATEGY: clone`, `GIT_DEPTH: 0`) because `kaapana-build` derives
its version tag from `git describe`, and a checkout that reconstructs a branch
ref — MR pipelines check out a detached `CI_COMMIT_SHA`.

The script unsets `DOCKER_AUTH_CONFIG` (docker ≥ 28 would let it override the
`docker login` that follows), logs into the registry and optionally docker.io (see
[docker.io accounts](#dockerio-accounts)),
prunes when asked, and runs `kaapana-build`. `build.log` is uploaded pass or
fail.

The docker CLI talks to the **host** daemon through a socket mount on the build
runner, which is what keeps the layer cache warm across pipelines.

`--docker-io-mirror` makes the builder pull docker.io images from
`mirror.gcr.io` and `public.ecr.aws/docker` first, and from docker.io last.
The builder image `moby/buildkit` comes from `mirror.gcr.io`, because
`public.ecr.aws/docker` carries only the official `library/*` images.

`kaapana-build` reads the `KAAPANA_GITHUB_TOKEN` project variable from the environment
and passes it to BuildKit as the `GIT_AUTH_TOKEN.github.com` secret, which
authenticates the GitHub repos that Dockerfiles fetch with `ADD <repo>.git#<ref>`.
Without it, the fetches are anonymous, and GitHub limits anonymous traffic. Cold
builds such as the "Build only, no cache" schedule fetch every repo and have failed with
`fatal: could not read Username for 'https://github.com'`.

### security

`security_scan` runs `kaapana-build --scan-only`, so the scan, the consolidation
and the report writing all happen inside `build_cli`'s `SecurityScanner` — the
job only calls it, and the same command reproduces everything locally. It needs
no build in the same pipeline: with `exec_build:false` it scans whatever tag this
commit already resolves to.

Its flags come from `CI_EXEC_SECURITY_SCAN_ARGUMENTS`, and it reads
`CI_EXEC_BUILD_ARGUMENTS` for `--latest` as well: the scan pulls the tags
`build_packages` pushed, so it has to derive them the same way.

The trivy DB is cached per runner (`key: trivy-db`). Reports land in `reports/`
and are kept forever:

| File                                       | Produced when                                      |
| ------------------------------------------ | -------------------------------------------------- |
| `consolidated_vulnerability_scan.json`     | `--vulnerability-scan` / `--offline-packages-scan` |
| `interactive_report.html`                  | same                                               |
| `gl-container-scanning-report.json`        | same — this is what GitLab's security widget reads |
| `consolidated_misconfiguration_check.json` | `--configuration-check`                            |
| `consolidated_sbom.json`                   | `--create-sboms`                                   |

The consolidated JSON is fetchable straight from the artifacts API, e.g. for a dashboard polling nightly run:

```
GET /api/v4/projects/:id/jobs/artifacts/:ref_name/raw/reports/consolidated_vulnerability_scan.json?job=security_scan
```

Coverage is container images plus the offline installer's bundled snap packages,
which is why `ci-base` carries snapd and squashfs-tools.

### deploy

Three jobs, all extending `.remote_execution_template` (`ci-base`, ansible
settings, `chmod 600` on the SSH key).

**`prepare_deployment`** resolves the version once for the whole pipeline:
`git describe --tags --always`, rewritten to `X.Y.Z-latest` when
`CI_EXEC_BUILD_ARGUMENTS` contains `--latest` — everything before the first
`-`, the rule `build_cli` applies. It then asks the registry whether
`kaapana-admin-chart` exists at that version and fails if not — deliberately
before any VM is created. Only then does it provision a Harvester VM or accept
`DEPLOYMENT_INSTANCE_FQDN` as the target, and write `artifacts/deployment.env`.

It is `interruptible: false`, so a newer pipeline cannot auto-cancel a run that
already owns a VM. The whole pipeline is non-interruptible from this point.

**`server_installation`** is the only job needing sudo on the target. It installs
microk8s and helm and raises kernel limits. `exec_server_installation:false`
skips it for prepared targets.

**`platform_deployment`** optionally undeploys first (`CI_EXEC_REDEPLOY`), then
runs `deploy_platform.yaml`. Artifacts: `deployment.log` (ending with the
Keycloak admin password), `undeploy.log`, `system_check.log` listing every
resource and its health, and a small `deployment.html` exposed as the deployment
report.

Depending on `CI_EXEC_REDEPLOY` and `CI_EXEC_SERVER_INSTALLATION` values, preflight target changes behaviour.

### integrationtest

`setup_integration_tests` extracts `CLIENT_SECRET` from the running platform and
passes it on as a dotenv artifact. Everything after it extends
`.integration_test_local`: `pip install --no-deps -e` the repo's test package
(the dependencies are already baked into `ci-base`, so only the current code is
registered), then pytest against `--host $VM_FQDN`.

| Job                       | Notes                                                                                                                                                                       |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scan_ports`              | nmap top-10 ports plus the allowed ports on the target VM; `--allowed-ports 22,80,443,11112`                                                                                |
| `first_login`             | Keycloak login; admin password change; the rest of the chain assumes it worked. Skipped after `exec_redeploy` when the target kept its data and the password is already set |
| `install_extensions`      | one job per extension, `retry: 2` ([below](#one-job-per-extension-and-workflow))                                                                                            |
| `send_data`               | DICOM upload, serial (`PYTEST_WORKERS: 0`), `retry: 2`; test data cached in `/data` on the deploy runner                                                                    |
| `run_workflows`           | one job per workflow of the platform, 2-hour timeout ([below](#one-job-per-extension-and-workflow))                                                                         |
| `run_extension_workflows` | the same for the workflows of an extension, each after the install job of its extension                                                                                     |
| `playwright_ui_tests`     | node + chromium from `ci-base`, one worker, `auth-setup` and `project-management` projects; publishes the Playwright HTML report                                            |

`exec_integration_test_jobs` narrows this set. Each job carries a rule that
turns it off when the input is non-empty and does not name it, so the default
`""` runs everything. Useful for target deployment where `first_login` should be skipped.

### maintenance

`sweep_deployment_vms` deletes deployment VMs whose pipeline has ended. They
leak because GitLab never cascades a retry: a retried `prepare_deployment`
provisions a new VM, and the `destroy_deployment` that already ran stays in its
old state. Retry `destroy_deployment` by hand to get the capacity back at once;
otherwise the sweep collects the VM.

Every VM carries the id of the pipeline that created it (label
`kaapana.io/ci-pipeline-id`). The sweep reads every `ci-*` VM in
`DEPLOYMENT_INSTANCE_HARVESTER_NAMESPACE`, asks GitLab for that pipeline and
decides, in this order:

1. younger than `VM_SWEEP_GRACE_HOURS`: kept
2. pipeline ended: deleted, except a VM started with `exec_destroy_delayed`,
   which is kept until `VM_SWEEP_KEEP_HOURS` after the pipeline's end
3. pipeline still running, or in a state the sweep does not know: kept
4. no label, or a pipeline GitLab no longer knows: deleted once older than
   `VM_SWEEP_MAX_AGE_HOURS`

The grace period outranks the keep window, so `VM_SWEEP_KEEP_HOURS=0` frees a
kept VM only once it is past the grace period.

The runner VMs share the namespace and are out of reach only because their
names lack the `ci-` prefix. **A VM meant to stay in the namespace must not be
named `ci-*`**, or the sweep will collect it.

Without `VM_SWEEP_APPLY=true` the run only reports, in the job log and in the
`vm_sweep.log` artifact. The pipeline status comes from the API through
`GITLAB_READ_API_TOKEN` (project access token, scope `read_api`, role
Reporter), because the job token may not read pipelines and `read_api` is all
the sweep needs. If GitLab does not answer, the run ends
on one ERROR line and touches nothing. A failed teardown turns the job red, and
on `develop`, release branches and release tags `if_ci_failing` attaches
`vm_sweep.log` to its issue.

For unattended runs, a schedule on `develop` sets `exec_vm_sweep`,
`VM_SWEEP_APPLY=true`, and `exec_unit_tests`, `exec_lint`, `exec_build`,
`exec_deploy` and `exec_integration_tests` to `false`. The run then carries
`preflight_variables` and `check_readthedocs` as well, because no input
switches those off. Daily is enough: the grace period and the keep window
decide what goes, not the frequency. Like every schedule it is paused by
`MAINTENANCE=true`; a web run with `exec_vm_sweep` clears the backlog without
lifting the pause.

### review

`mr_review` and `mr_review_rerun` ([review.yml](../pipeline/review.yml)) post
one advisory note on the MR. The model gets the MR title, description and diff,
and the description of up to five linked issues: closed, mentioned, or named
by the branch. **Confidential issues and comments are left out**.

### clean

`destroy_deployment`'s `needs:` list **is the teardown barrier**: with
`when: always` the job starts once every listed job is terminal. Any job that
touches the test VM has to appear there, `optional: true` so reduced pipeline
shapes stay valid. Its rules, in order: never when the target came from
`DEPLOYMENT_INSTANCE_FQDN`; delayed by 4 hours when `exec_destroy_delayed`;
otherwise always. A failing run skips the delayed job, because a job it needs
failed, and leaves the VM to [the sweep](#maintenance).

`if_ci_failing` runs on failures of `develop`, `release/*` branches and release
tags `X.Y.Z` only (never for FQDN targets). It
needs _every_ job in the pipeline, because `when: on_failure` watches only the
jobs it needs. `artifacts: true` marks the jobs whose logs are attached to the
ticket it opens — never set that on a job whose artifacts contain secrets. It
then posts to Slack.

## What passes between jobs

| Handoff                               | Carrier                                                                                                                                                      |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| built images and charts               | the registry, tagged with `git describe` of the commit                                                                                                       |
| where the test system is              | `artifacts/deployment.env` (dotenv: `VM_FQDN`, `VM_USER`, `VERSION_TAG`), with `DEPLOYMENT_INSTANCE_*` as the fallback when `prepare_deployment` did not run |
| platform credentials                  | `artifacts/integration_test_setup.env` (dotenv: `CLIENT_SECRET`)                                                                                             |
| platform state                        | nothing but `needs:` order along `first_login` → `send_data` → `run_workflows`, and from an `install_extensions` job to the workflows of that extension      |
| "everything that used the VM is done" | `destroy_deployment`'s `needs:` list                                                                                                                         |

## Templates

| Template                     | Carries                                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------------------------ |
| `.test_template`             | unittest-stage runner tag, `python:3.12`, 5-minute timeout, pip cache, the `exec_unit_tests` rule      |
| `.pytest_template`           | plus the cobertura coverage report                                                                     |
| `.build_cli_env`             | build runner tag, `ci-base`, `environment: $REGISTRY_ENV`, full clone with tags, branch reconstruction |
| `.remote_execution_template` | deploy runner tag, `ci-base`, ansible env, SSH key permissions                                         |
| `.integration_test_local`    | the pytest invocation, `needs:` on the setup job, JUnit + log artifacts                                |

## Runners

The runner fleet and its management are documented in
[`ci-fleet-setup.md`](ci-fleet-setup.md) — the declared fleet, the `ci_fleet.py`
commands (list / status / up / down), the required `.env`, and how to add a
runner.

## The ci-base image

One tool image for every job that needs more than plain Python:
[`ci/images/ci-base/Dockerfile`](../images/ci-base/Dockerfile). Contents: git,
docker CLI + buildx, helm (which `kaapana-build`
requires), trivy, dcmtk, nmap, jq, ansible, node 22 + npm, chromium for
playwright, snapd + squashfs-tools for the offline-package scan, and the pinned
Python test dependencies.

## Registries

Each registry has its own `CI_REGISTRY_URL` / `CI_REGISTRY_USER` /
`CI_REGISTRY_TOKEN` rows, stored under an environment _scope_
(`DKFZ_CONTAINER_REGISTRY`, `HIFIS_CONTAINER_REGISTRY`). Jobs declare
`environment: name: $REGISTRY_ENV`, so GitLab hands them the rows of that scope.

`REGISTRY_ENV` is required in every pipeline: `preflight_variables` always runs
with that environment, so it validates the `CI_REGISTRY_*` rows of that scope,
and fails when `REGISTRY_ENV` is empty.

Switching registry is two steps:

1. Set `REGISTRY_ENV` to the scope name. Spell it exactly — a typo silently
   falls back to the `All (default)` rows.
2. Check that `DOCKER_AUTH_CONFIG` has an entry for the new host.

### `DOCKER_AUTH_CONFIG`

Runners pull the job image with this, before any job script runs:

```json
{
  "auths": {
    "registry-1": { "auth": "<base64 user:token>" },
    "registry-2": { "auth": "<base64 user:token>" }
  }
}
```

Keep an entry for every registry in rotation, so switching never breaks image
pulls. Each token must be a deploy token with `read_registry` on the GitLab
instance that owns that registry.

| Symptom                                                                                                                                            | Cause                                                                                                                                                       |
| -------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Job dies in _prepare_ with `failed to pull image … access forbidden`, and no `Authenticating with credentials from $DOCKER_AUTH_CONFIG` in the log | No entry for that host                                                                                                                                      |
| `Login Succeeded`, then `denied` on push                                                                                                           | docker ≥ 28 also reads `DOCKER_AUTH_CONFIG` from the job environment, where it overrides `docker login`. Pushing jobs must `unset DOCKER_AUTH_CONFIG` first |

### docker.io accounts

`DOCKER_IO_CONFIG` is a File-type variable with one or more docker.io
accounts. The JSON stays in its file, so it never appears in the job
environment:

```json
{ "<user-1>": "<token-1>", "<user-2>": "<token-2>" }
```

`build_packages` and `server_installation` run
`ci/ci-code/utils/select_docker_io_credential.py` and read the chosen user and
token from its output as data. It:

1. asks Docker Hub for a pull token per account and skips rejected accounts,
2. reads `ratelimit-remaining` from the `ratelimitpreview/test` manifest, a
   request that does not count as a pull,
3. exports the account with the most pulls left as `DOCKER_IO_USER` and
   `DOCKER_IO_PASSWORD`. An account without a pull limit wins at once.

- Without a usable account both stay empty and the job pulls anonymously, it
  does not fail.
- The job log names the accounts and their remaining pulls, never a token.
- GitLab does not mask the tokens. It can only mask a whole variable value, not
  a token inside the JSON. So never print `DOCKER_IO_PASSWORD` or the file, and
  do not use `set -x` in these jobs.
- To rotate, add the new account to the JSON and remove the old one.

## The DKFZ proxy

- For deployment on the targets behind the proxy, variables need to be set: `HTTP_PROXY, HTTPS_PROXY`

## Release pipelines

Pushing a protected tag `X.Y.Z` starts a normal pipeline with two differences,
both from `build_packages`'s tag rule: `rules:variables` swaps the registry
credentials to the protected `RELEASE_REGISTRY_*` triple, and the build is forced
cold (`docker system prune --all --volumes`). Images and charts land in the
release registry tagged `X.Y.Z`.

A push to `develop` or to a `release/*` branch starts a full pipeline, and a
failure on either, or on a release tag, opens an issue and posts to Slack.

When a new release branch is cut, point the release nightly schedule at the new
branch, never at a tag.

**Never create `REGISTRY_URL`, `REGISTRY_USER` or `REGISTRY_TOKEN` as project
variables.** A project variable outranks `rules:variables`, so their mere
existence sends a release build to the CI registry. That broke the 0.7.0 release.
The CI registry is configured under the `CI_REGISTRY_*` names instead.

## One job per extension and workflow

`install_extensions`, `run_workflows` and `run_extension_workflows` are matrices,
so GitLab shows, retries and judges each entry on its own.

- **Add an extension or workflow:** add its name to the matrix in
  [integration-tests.yml](../pipeline/integration-tests.yml). `ci_config_tests`
  fails while the lists differ from the extension collection or the `ci-config`
  files. A file whose testcases are all `ci_ignore` gets no job.
- **Allow one workflow to fail:** add a rule with `allow_failure: true` for its
  `$WORKFLOW` above the last rule of `run_workflows`. All others stay blocking.
- **Failed install:** only the workflows of that extension are skipped.
- **Limit:** `destroy_deployment` needs every one of these jobs, and GitLab
  allows 50 `needs`. `ci_config_tests` checks the number.

How many of them run at once depends only on the free slots of the deploy runner.

## Workflow testcases (`ci-config`)

The workflow jobs read the YAML documents of one `<chart>/ci-config/<name>.yaml`
each. A document is one testcase: the document is the payload for
`kaapana-backend/client/workflow`, and the test passes when the triggered
workflow reaches a successful state. Three fields steer the CI and never reach
the platform:

| Field                   | Meaning                                                                                                                                              |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ci_step: <name>`       | the handle of this testcase, what a `ci_after` points at. Unique across all collected files, and only needed on a testcase something else depends on |
| `ci_after: [<name>, …]` | this testcase runs only after those testcases, on the same worker                                                                                    |
| `ci_ignore: true`       | collect but do not run. Reported as passed, so it is not usable as a prerequisite                                                                    |

**Everything is parallel by default.** A testcase without `ci_after` forms a group
of its own, so the workers distribute them freely. Documents of one file are _not_
a sequence: several documents usually mean parameter variants, and those must
stay independent.

**Declare a sequence only when a testcase needs state another one produces.**
Prerequisites, not positions:

```yaml
dag_id: "tag-dataset"
ci_step: evaluate-segmentations-tag-test
# ... tags one series with TEST
---
dag_id: "tag-dataset"
ci_step: evaluate-segmentations-tag-pred
# ... tags one series with PRED
---
dag_id: evaluate-segmentations
ci_step: evaluate-segmentations
ci_after:
  - evaluate-segmentations-tag-test
  - evaluate-segmentations-tag-pred
# ... selects its input by exactly those tags
```

Connected testcases become one xdist group, ordered so prerequisites run first.
The order follows the declarations, not the position in the file, so documents can
be reordered freely. The group is named after the alphabetically first `ci_step`
in it and appears in test ids as `test_workflow[dag]@group`.

**What is checked.** A name declared twice, a `ci_after` pointing at a name no
collected testcase declares, and a cycle all abort collection before any workflow
is triggered. At runtime each testcase verifies its prerequisites succeeded and
fails with `prerequisite '<name>' did not run on this worker` otherwise, so a
broken order is never silent.

**With several workers, `--dist loadgroup` is required.** The CI jobs run without
workers and need nothing. The
xdist default `load` hands each test to the next free worker and ignores the
group, which would split a group and fail every testcase whose prerequisite ran
elsewhere; collection therefore aborts when a `ci_after` is declared without
`loadgroup`. `loadgroup` guarantees only that a group stays on one worker, not the
order within it — that is why the order comes from the declarations and is checked
at runtime. See the [xdist distribution
modes](https://pytest-xdist.readthedocs.io/en/stable/distribution.html). A run
without `-n` needs nothing: one process keeps every group together.

**Limits worth knowing.** A `ci_after` across files only resolves if both files are
collected in the same run. A CI job collects one file, so keep a sequence in one file. And an order says nothing about state: if another testcase overwrites
the tags in between, the prerequisite is still green and the consumer still fails.
Prefer independent testcases over long chains.

Single testcase against a running platform:

```bash
pytest -s ci/ci-code/integration_tests/tests/test_run_workflows.py \
  --host <vm-fqdn> --client-secret <secret> \
  --files data-processing/kaapana-plugin/extension/kaapana-plugin-chart/ci-config/evaluate-segmentations.yaml
```

## Reports GitLab renders

Four report types are wired up. Only GitLab reads them; no job does.

| Report               | Produced by                                                              | Where it shows                                        |
| -------------------- | ------------------------------------------------------------------------ | ----------------------------------------------------- |
| JUnit                | every pytest job, `ui_e2e_tests`, `ui_unit_tests`, `playwright_ui_tests` | pipeline **Tests** tab, failed-test summary in the MR |
| Coverage (cobertura) | the pytest jobs that pass `--cov`                                        | coverage badge, line markers in the MR diff           |
| Code Quality         | every `lint` matrix entry                                                | MR **Code Quality** widget                            |
| Container scanning   | `security_scan`                                                          | MR security widget, vulnerability report              |

Coverage is per suite — each job measures the one directory it exercises, and
GitLab merges the reports for the diff view.

A job reports coverage when it extends `.pytest_template` and its `pytest` call
passes the [`--cov`](https://pytest-cov.readthedocs.io/en/latest/) flags. With
one of the two missing, the job passes and reports nothing. What the measurement
leaves out is set once in [`.coveragerc`](../../.coveragerc).

## Adding a test suite and its job

### The suite

Put the suite in a `tests/` directory inside the import root, the directory
that holds the `app/` package. That is `docker/files/tests/` for most services
and `docker/tests/` for a few. Name the files `test_*.py`, which is what pytest
[discovers](https://docs.pytest.org/en/stable/explanation/goodpractices.html#conventions-for-python-test-discovery)
by default.

The job is a `python:3.12` container with the repository checked out. It
installs the suite's `requirements.txt` and nothing else: no base image, no
database, no deployed platform. The suite supplies the rest itself, with the
imports below and a stand-in for every service a route talks to. The three
suites in the table below show how.

A `conftest.py` beside the tests adds what that runner is missing. Three lines
at most, below the imports they need:

```python
# Every suite: the app code is not an installable package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Only if settings are read at import time. Dummy values do, as long as nothing connects.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

# Only if the app imports modules that ship in the base image alone.
sys.modules.setdefault("kaapanapy", types.ModuleType("kaapanapy"))
```

[notification-service's](../../services/base/notification-service/docker/files/tests/conftest.py)
conftest carries all three, [portal-api's](../../services/base/portal-api/docker/tests/conftest.py)
only the path line.

Pin the suite's test dependencies with `==` in its own `requirements.txt`. The
job installs that one file and nothing else, in particular not the
`constraints/` files that the image build applies.

Take the cheapest level that reaches the behaviour under test, and start from
the suite that already works that way:

| Level                                                                                   | Use when                                       | Start from                                                                                           |
| --------------------------------------------------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| plain pytest                                                                            | the logic is reachable without a request       | [dicom-web-filter](../../services/data-separation/dicom-web-filter/docker/files/tests/test_scope.py) |
| [`TestClient`](https://fastapi.tiangolo.com/tutorial/testing/)                          | a route whose database dependency can be faked | [notification-service](../../services/base/notification-service/docker/files/tests/test_read_all.py) |
| [`AsyncClient`](https://fastapi.tiangolo.com/advanced/async-tests/) on SQLite in memory | a route that needs real database behaviour     | [workflow-api](../../services/base/workflow-api/docker/files/tests/unit/conftest.py)                 |

### The job

To add a test suite to the CI, create a new job in
[`ci/pipeline/unit-tests.yml`](../pipeline/unit-tests.yml) that points pytest at
the suite's directory, not at a single file. The following yaml snippet can be
used as a starting point:

```yaml
<name>_tests:
  extends: .pytest_template
  script:
    - pip install -r $KAAPANA_DIR/<suite>/requirements.txt
    - pytest $KAAPANA_DIR/<suite> --junitxml=<name>_report.xml
      --cov=<the app directory this suite exercises>
      --cov-report=term --cov-report=xml:coverage.xml
  artifacts:
    reports:
      junit:
        - <name>_report.xml
```

`workflow_api_tests` is this snippet filled in.
[Reports GitLab renders](#reports-gitlab-renders) covers what the `--cov` flags
report, and the steps under [Adding a job](#adding-a-job) apply as well.

## Adding a job

A service unit-test suite is usually not a job: if the service keeps `app/` and
`tests/` side by side, add it to the `service_tests` matrix instead. A job of
its own means the layout differs, and that job says how. For everything else:

1. Extend the right template instead of repeating its settings.
2. Gate it with `rules:` on the matching `exec_*` input. The input must be declared
   in the stage file's own `spec:` block and passed down from the `include:` block
   in [`.gitlab-ci.yml`](../../.gitlab-ci.yml).
3. Needs a CI/CD variable that is not checked yet? Add it to `preflight_variables`.
4. Need docker? Prefer a plain daemonless service; a privileged dind service must
   use the fully-qualified image name (see `task_api_tests`).
5. **Add the job to `if_ci_failing`'s `needs:` list** (`optional: true`;
   `artifacts: true` only if its logs should feed the failure ticket — never for
   jobs whose artifacts contain secrets). If the job uses the test VM, **also add
   it to `destroy_deployment`'s `needs:` list**, the teardown barrier.
6. Talks to anything internal or job-local? Extend `NO_PROXY`/`no_proxy`, both
   casings. A nested `docker build` needs the proxy as a build arg.
7. New dependency between stages? Declare it in the header of the stage file that
   consumes it.

## Tokens & secrets

All are project variables (Settings > CI/CD > Variables), masked, unless noted.

| Variable                      | Used by                                                                                           | What it is                                                                                                                                                  |
| ----------------------------- | ------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CI_REGISTRY_TOKEN`           | `build_packages`, `build_ci_image`, deploy, security scan (as `REGISTRY_TOKEN`)                   | Registry push/pull token. Scoped by `REGISTRY_ENV`. See [Registries](#registries)                                                                           |
| `RELEASE_REGISTRY_TOKEN`      | `build_packages` on release tags (as `REGISTRY_TOKEN`)                                            | Release registry token. Protected, release tag pipelines only                                                                                               |
| `DOCKER_AUTH_CONFIG`          | runners, for pulling job images                                                                   | Docker auth JSON with a `read_registry` deploy token per registry host. See [`DOCKER_AUTH_CONFIG`](#docker_auth_config)                                     |
| `DOCKER_IO_CONFIG`            | `build_packages`, server installation                                                             | File-type. docker.io accounts as `{"<user>": "<token>", ...}`, avoids pull rate limits. Optional, see [docker.io accounts](#dockerio-accounts)              |
| `KAAPANA_GITHUB_TOKEN`        | `build_packages`                                                                                  | GitHub token without scopes, for the GitHub repos that Dockerfiles `ADD`. Optional. An expired token fails every fetch, so set a reminder before it expires |
| `GITLAB_API_TOKEN`            | `if_ci_failing` (issues, Slack links), runner management ([ci-fleet-setup.md](ci-fleet-setup.md)) | GitLab API token. **Currently not its own variable:** `.gitlab-ci.yml` aliases it to `CI_REGISTRY_TOKEN`. A same-named project variable overrides the alias |
| `GITLAB_READ_API_TOKEN`       | `sweep_deployment_vms`                                                                            | Project access token, scope `read_api`, role Reporter                                                                                                       |
| `AI_REVIEW_GITLAB_TOKEN`      | `mr_review`, `mr_review_rerun`                                                                    | Project access token `AI Review`, scope `api`, role Reporter, expires 2027-09-25. See [review](#review)                                                     |
| `BLABLADOR_API_TOKEN`         | `mr_review`, `mr_review_rerun`, `if_ci_failing`                                                   | Blablador (FZ Jülich LLM API) key                                                                                                                           |
| `SLACK_BOT_TOKEN`             | `if_ci_failing`                                                                                   | Slack bot token for failure notifications                                                                                                                   |
| `KAAPANA_READTHEDOCS_TOKEN`   | `check_readthedocs`                                                                               | ReadTheDocs API token                                                                                                                                       |
| `DEPLOYMENT_INSTANCE_SSH_KEY` | preflight, deploy, integration tests                                                              | File-type. SSH private key for the deployment target                                                                                                        |
| `HARVESTER_KUBECONFIG`        | deploy, `destroy_deployment`, `sweep_deployment_vms`                                              | File-type. Harvester access, needed when `DEPLOYMENT_INSTANCE_FQDN` is empty                                                                                |
| `CLIENT_SECRET`               | integration tests                                                                                 | Not a project variable. `setup_integration_tests` reads it from the deployed platform and passes it on in a dotenv artifact                                 |

When you recreate a token, update its row here.

## Known gaps

- Between the integration test jobs, `needs:` order is the only guarantee.
  `first_login` → `send_data` → `run_workflows` pass
  platform state along.
- `install_extensions` and `send_data` carry `retry: 2` — known flakiness.
- Several pytest jobs still extend `.test_template` and pass no `--cov` flags,
  so they report no coverage, `kaapana_client_tests` and `kube_helm_tests`
  among them.
  [Reports GitLab renders](#reports-gitlab-renders) has the two conditions a
  job has to meet.
