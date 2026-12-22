# The PAI job catalog for EDH

> Want to run one of these jobs? Start with [the tutorials](../docs/tutorials/README.md).

Status (2026-12-21): [partly tested live](../README.md#validation-status). Six built-in entries ran live on AWS
Batch, and `gpu-check` also on Amazon EKS.

What you get: the reference for the job catalog, the ready-made jobs that you run through EDH. It covers the entries,
your team's own entries (overlays) and the compiled lock.

An entry is one job, and a preset is its size, for example `smoke` for a short test and `full` for a real run. Each
entry is typed (settings, inputs, outputs, presets, limits) and safe by default: cheap default presets, time limits,
and no secrets in values. You run it with `pai edh run <entry>` on AWS Batch or Amazon EKS. `--local` runs the same
image on the GPU of your own machine. Local runs and launches from the EDH portal are not tested live.

The sources are the YAML files in this folder. `pai edh catalog compile` turns them into one committed JSON lock,
`catalog.lock.json`. Everything else reads only the lock:

- `edh-on-aws/infra` renders the job definitions, one job role per entry, and the job profiles for Amazon EKS
  (output `catalog_eks_profiles`, which `edh-on-aws/eks` takes as `catalog_profiles_json`);
- the `pai` CLI builds its flags, help and requests from it, and also the portal card
  (`pai edh catalog show <entry> --portal`) and `pai edh tree`.

The tables on this page are written by hand; `pai edh catalog --all` prints the current list. A team adds its own
entries in an overlay, without changing PAI code.

## Built-in entries

"Runs on" lists the backends that an entry declares, with the AWS Batch compute in parentheses. A backend that the
status does not name is not tested live, and so are local runs.

| Entry | What it does | Runs on | Default | Live status (2026-12-21) |
|---|---|---|---|---|
| `gpu-check` | Checks that a job gets a GPU; prints the GPU and CUDA version | Batch (`isaac-lab`), EKS, local | on | Tested live on AWS Batch and EKS |
| `gpu-check-gr00t` | The same check on the GR00T compute | Batch (`gr00t`), local | on | Tested live on AWS Batch |
| `isaac-lab-ppo` | Trains a policy with Isaac Lab PPO; by default a G1 humanoid learns to walk | Batch (`isaac-lab`), EKS, local | on | Tested live on AWS Batch: G1 walking and UR10 reach. Failed live: `Isaac-Lift-Cube-Franka-v0` |
| `gr00t-n17-finetune` | Fine-tunes NVIDIA GR00T N1.7 on a LeRobot v2 dataset | Batch (`gr00t`), EKS, local | on | Partly tested live on AWS Batch: the 15-step smoke run. Not tested live: the full fine-tune |
| `arena-smoke` | Runs one Isaac Lab Arena episode with cameras, to prove rendering | Batch (`isaac-lab`), EKS, local | on | Tested live on AWS Batch; logs only, no run recorder |
| `arena-g1-velocity-eval` | Scores a G1 walking policy in Isaac Lab Arena | Batch (`isaac-lab`), EKS | on | Tested live on AWS Batch; it writes no run record yet |
| `arena-g1-dex3-eval` | Scores a GR00T G1 Dex3 checkpoint in Arena | Batch (`isaac-lab`), EKS, local | off | Not available yet. Needs an image with the `arena-dex3-io=v2` feature |
| `gr00t-n16-finetune` | Fine-tunes NVIDIA GR00T N1.6 | Batch (`gr00t`), EKS, local | off | Not tested live. Needs the N1.6 image under a unique `n16-<commit>` tag (12 hex characters) |
| `gr00t-n17-finetune-4gpu` | The N1.7 fine-tune on one 4-GPU instance | Batch (`gr00t`), EKS (`gpu-4x` pool) | off | Not tested live. Needs GR00T compute with 4 or more GPUs per instance |
| `cosmos3-nano-generate` | Generates a video clip with Cosmos 3 Nano | EKS, local | off | <!-- cosmos-status --> Tested live once on EKS (2026-12-22). Needs the job image and the staged weights: [images/cosmos3-job](images/cosmos3-job/README.md) |

The image label `ai.pai.feature.arena-dex3-io=v2` marks the explicit-input and results-upload change to the image's
`arena_g1_eval.sh`.

Maturity, which `pai edh catalog` prints, is the entry's own label: `validated`, `preview`, `experimental`,
`needs-change` or `deprecated`. It is not the live-test record.

Pipelines chain entries, and AWS Batch keeps their order. Neither built-in pipeline is tested live:

- `g1-velocity-train-eval` trains `isaac-lab-ppo` on the G1 task, then scores it with `arena-g1-velocity-eval`.
- `gr00t-n17-g1-train-eval` fine-tunes on G1 Dex3 data, then gates the result with `arena-g1-dex3-eval`. It is offered
  once that entry is deployed.

### Why the deployment skips an entry

The apply deploys an entry only when:

- it is on;
- its image is in the image lock, the list of exact image versions your jobs run, with the features it needs;
- its compute is deployed, and the entry fits that compute.

Otherwise the apply skips the entry with a reason, and does not fail. This output shows each entry's state and what
to do:

```bash
terraform -chdir=edh-on-aws/infra output catalog_front_door   # not tested live
```

| Reason | What it means | What to do |
|---|---|---|
| `off` | Not in `catalog_enabled`, or off by default when that list is not set | List it in `catalog_enabled` in `edh-on-aws/infra`. The list replaces the default set, so name every entry you want |
| `needs-image` | Its image is not in the image lock | Run `pai edh admin catalog images <entry> --build --write-lock` |
| `needs-change` | The locked image lacks a feature that the entry requires | Rebuild the image with that feature, then lock it again |
| `needs-contract` | Batch: the entry needs the run recorder, and its locked image has none | Run `pai edh admin catalog images <entry> --build --write-lock` |
| `needs-adoption-value` | A value only you can supply is missing: an `{adoption.*}` value, a required secret or the outputs bucket | Set what the output names: `catalog_adoption_values`, `catalog_secrets` or `catalog_buckets` |
| `no-component` | Batch: the entry's compute component has no queue for EDH | Apply the component with `enable_batch = true`, then `edh-on-aws/infra` |
| `does-not-fit` | Batch: the entry does not fit the compute's instance type | Choose a larger instance type for the component |
| `no-pool` | EKS: the pool that the entry names is not defined | Add the pool to `gpu_pools` in `edh-on-aws/eks` |

Name the entry when you lock its image: without ids, the command locks only the images of the entries that are on by
default. Add `--project-name <project_name>` when your PAI `project_name` is not `physical-ai`. After each fix,
apply `edh-on-aws/infra` again. [Deploy an entry](../docs/training-jobs.md#deploy-an-entry) walks through it.

## The loop

1. Edit `entries/<id>.yaml`. Raise its `version` whenever the compiled entry changes, or the compiler refuses it.
2. Check the sources, write the lock, and commit the lock with the sources. Both commands run offline, without AWS
   or EDH:

   ```bash
   pai edh catalog validate            # offline
   pai edh catalog compile             # offline
   ```

   `validate` prints `ok`, or the findings and exit code 9. `compile` prints `wrote <lock> (<digest>)`.
3. Lock the images and deploy, with AWS credentials ([the run recorder](job-layer/README.md) explains the first
   command):

   ```bash
   pai edh admin catalog images <entry_ids> --project-name <project_name> --build --write-lock   # tested live
   terraform -chdir=edh-on-aws/infra apply                                                     # tested live
   ```

`pai edh catalog compile --check` writes nothing and exits 9 when the committed lock is stale. The unit tests run the
same check. `python -m pai.edh.catalog` runs `compile` and `validate` without the rest of the CLI, for CI images.

## `extends` and team overlays

`extends: <parent>` derives an entry. Maps merge recursively, lists replace, and a backend set to `false` is removed.
The child sets `id`, `version` and `title`, and the merged entry is validated in full. Overlay entries cannot reuse a
built-in id, so derive them with `extends`.

A team overlay is a folder in the team's repository with `overlay.yaml` (kind `Overlay`), `entries/<id>.yaml` and
`pipelines/<id>.yaml`:

```yaml
apiVersion: pai.edh/job-catalog-v1
kind: Overlay
requires_base_digest: "sha256:<64 hex>"   # optional: refuse another built-in catalog
disable: [gr00t-n17-finetune-4gpu]        # built-ins this team never deploys
images: {}                                # extra or replaced image keys
scopes:
  team-datasets: {bucket: "{adoption.team_datasets_bucket}", prefix: "robots/"}
```

Compile the team's lock: the built-ins plus the overlay, minus the disabled entries.

```bash
pai edh catalog validate --overlay <dir>                                    # tested live
pai edh catalog compile --overlay <dir> --out <dir>/catalog.lock.json       # tested live
```

Point Terraform at that lock with `catalog_lock_path` in `edh-on-aws/infra`. Point the CLI at it with
`PAI_EDH_CATALOG_LOCK` (tested live), or with `edh.catalog.lock` in the repository's `config.json` (not tested live).
The folder [`examples/overlay/`](examples/overlay/) holds an example. The guide [Bring your own job into the
catalog](../docs/catalog-onboarding.md) walks through a tested team entry.

The CLI finds the lock in this order: `PAI_EDH_CATALOG_LOCK`, then `edh.catalog.lock` (relative to the folder of
`config.json`), then this folder's `catalog.lock.json`. A configured lock that does not exist is an error, never a
silent fallback. One exception: `pai edh admin catalog images` ignores `PAI_EDH_CATALOG_LOCK`, so pass a team's lock
to it with `--lock <dir>/catalog.lock.json`. `compile` takes overlays from `--overlay`, else
`PAI_EDH_CATALOG_OVERLAYS`, else `edh.catalog.overlays`.

## Run ids and where outputs land

A run id is `<entry>-<yymmdd>-<hhmmss>-<4 hex>` in UTC, at most 51 characters, and also the job name. Portal runs on
AWS Batch get `<entry>-j<12 hex of the job id>`. The layout is the same on every backend:

| What | Where |
|---|---|
| Outputs, kept 14 days | `s3://<checkpoints-bucket>/edh-runs/<entry>/<run-id>/` |
| What the run recorder saves after a failure or at the time limit | `s3://<checkpoints-bucket>/edh-runs/<entry>/<run-id>/partial/` |
| Kept copies, versioned (`pai edh runs keep`, not tested live) | `s3://<models-bucket>/edh-runs/<entry>/<run-id>/` |
| The run record: `run.json`, `status.json`, `heartbeat.json` | `s3://<records-bucket>/v1/runs/<entry>/<run-id>/` |
| Redacted logs | `s3://<records-bucket>/v1/logs/<entry>/<run-id>/` |
| The index record | `s3://<records-bucket>/v1/index/<yyyy-mm>/<entry>/<run-id>.json` |

## Writing an entry

Sources are YAML 1.2 core, read strictly. The compiler refuses anything another YAML tool could read differently:

- `yes`, `no`, `on`, `off`, `y`, `n`, octal (`0755`), sexagesimal (`1:30`) and dates: write `true` or `false`, or
  quote the string;
- floats: quote decimal numbers (`"0.5"`);
- duplicate keys, anchors and aliases, explicit tags, and more than one document;
- unknown keys at any depth.

The schema [`schema/workload.v1.schema.json`](schema/workload.v1.schema.json) documents every field. The essentials:

| Field | Meaning |
|---|---|
| `id`, `version` | `^[a-z][a-z0-9-]{1,30}[a-z0-9]$`, permanent; raise `version` when the compiled entry changes |
| `title`, `summary`, `description`, `docs`, `maturity`, `maturity_note` | Documentation; editing them never changes the digest |
| `enabled_by_default` | Whether the deployment includes the entry when `catalog_enabled` is not set |
| `image` | `{key, contract (v1 or none), requires_contract, requires_features}`; the key is one of `catalog.yaml` |
| `entrypoint` | `cmd` (the image CMD's arguments; `[]` keeps it) or `cmd_from`; `entrypoint` replaces the ENTRYPOINT through the run recorder |
| `resources` | `gpus`, `vcpus` and `memory_mib` (needed for Batch), `shm_mib`, `scratch_gib`, `ulimits`, `gpu_memory_min_gib`, `rt_cores` |
| `backends` | `preferred`, `batch`, `eks`, `local`; `false` removes an inherited backend |
| `settings.<key>` | One environment variable each: `{env, type, default, required, help, ...}` |
| `constants.<ENV>` | Fixed values; deploy-time placeholders only as whole values |
| `inputs.<key>` | S3 inputs: `{format, env, kinds, scopes, required, default, flag, derive, require, local}` |
| `outputs` | `env` (run-time templates), `local_dir`, `collect_on_failure`, `artifacts`, `metrics`, `progress` |
| `presets.<name>` | `{settings, max_runtime, expected, note}`, plus `default_preset` and `portal_preset` |
| `limits` | `max_runtime` (at most 24 h), `startup_allowance` (5 min to 2 h), `upload_grace` |
| `secrets.<key>` | `{ref, env: <NAME>_SECRET_ID, required}`; the deployment maps `ref` to a Secrets Manager ARN |
| `produces`, `next`, `rules`, `policy` | Artifact kinds made, follow-up hints, cross-setting rules, override policy |

Setting types are `string`, `integer`, `number` (decimal strings), `boolean`, `enum`, `duration`, `s3-uri`,
`s3-prefix` and `sha256`. Rules come from a closed list: `divisible`, `all-or-none`, `at-most-one`, `at-least-one`,
`requires-gpus` and `same-bucket`. Every preset must satisfy every rule, and the CLI checks them again before any EDH
call.

### Placeholders

| Phase | Placeholders | Allowed in | Filled in by |
|---|---|---|---|
| Deploy | `{aws.region}`, `{outputs.bucket}`, `{records.uri}`, `{foundation.datasets_bucket}`, `{foundation.models_bucket}`, `{adoption.<name>}`, and `{project}` in image repositories | Constants, input defaults, scope buckets, image repositories; always the whole value | The deployment; `{adoption.*}` from `catalog_adoption_values` |
| Run | `{run.id}`, `{outputs.prefix}`, `{outputs.uri}` | `outputs.env` | The run recorder, the CLI in legacy mode, the EKS admission policy |
| CLI | `{settings.<key>}`, `{producer.<input>.inputs.<name>}` | `produces[].attributes`, input `derive` | The CLI |
| Pipeline | `{params.<name>}`, `{steps.<step>.outputs}` | Pipeline `set` and `inputs` | The CLI |

An unresolved deploy-time placeholder never fails a deployment. An input default is dropped, so the input becomes
required per run. An optional constant group is left out. An entry that misses a required value is skipped
(`needs-adoption-value`).

### What the validator refuses

Besides the schema, the compiler checks every merged entry. It refuses:

- **reserved names:** environment names that start with `PAI_`, `AWS_` or `NVIDIA_`, except `AWS_REGION` and
  `AWS_DEFAULT_REGION` as constants with `{aws.region}`;
- **other names:** `HF_ENDPOINT`, `HF_HUB_OFFLINE`, `TRANSFORMERS_OFFLINE` and `PYTHONUNBUFFERED` other than as
  constants, secret-like names (`TOKEN`, `SECRET`, `KEY`, `PASSWORD`) outside `secrets`, one variable set twice, and
  colliding flags;
- **values:** anything that looks like a credential, and literal account ids, Regions, ARNs, IP addresses or buckets.
  Use placeholders, so that the catalog holds no environment values;
- **shapes:** a Batch backend without vCPUs and memory, shared memory above the memory, and multi-node keys. Also an
  entrypoint override on Batch without the run recorder, and a required secret with an EKS backend;
- **time:** a preset under 60 s or above the entry's limit, and an upload grace of half a preset's runtime or more;
- **references:** unknown image keys, scopes, kinds or attributes, `extends` deeper than 2 levels or in a cycle, and
  broken `next` hooks, imports or pipelines;
- **budgets:** a request environment above 4096 bytes of JSON, and a run recorder contract above 2048 bytes;
- **non-canonical values:** non-ASCII strings, non-integer numbers, and control characters other than newline and tab.

Findings name the file, the line and the JSON pointer, and never quote a value that looks like a secret.

## Files

| Path | What it is |
|---|---|
| `catalog.yaml` | Kind `Catalog`: image keys, named S3 read scopes, artifact kinds |
| `entries/<id>.yaml` | Kind `Workload`: one built-in entry per file; the file name is the id |
| `pipelines/<id>.yaml` | Kind `Pipeline`: built-in pipelines, each a DAG of entries |
| `catalog.lock.json` | The compiled lock of the built-ins; never edited by hand |
| `schema/*.schema.json` | JSON Schema of the sources, the lock and the run records |
| `examples/overlay/` | An example team overlay with two derived entries |
| `job-layer/` | [The run recorder](job-layer/README.md): the small layer that `pai edh admin catalog images --build` adds to catalog images |

The Python code is in `pai/edh/catalog/`. Reading the lock needs only the standard library; compiling it needs PyYAML
6 or later.

## The lock

`catalog.lock.json` (schema `pai.edh/job-catalog-lock-v1`) holds, per entry:

- `compiled`: the normalized entry, with `extends` merged, every default filled in and the documentation removed. It
  adds `order` (the source order of settings, inputs, presets and constants) and `derived` (values the deployment
  needs, such as runtimes in seconds and the run recorder's contract template);
- `digest`: the `sha256` of the canonical JSON of `compiled`, which Terraform can recompute to refuse a hand-edited
  lock;
- `marker`: `v1/<version>/<first 12 hex of the digest>`, the `PAI_CATALOG` value of the deployed definition, which
  shows drift between a checkout and the deployment;
- `docs`, `origin` (`builtin` or `overlay`) and `extends`.

`catalog_digest` covers all entries, pipelines, image keys, scopes and kinds. `min_cli_version` is the oldest CLI
that understands the lock; an older CLI refuses it. New schema fields are optional and written only when a source
sets them, so existing digests stay stable. The CLI verifies every digest when it loads the lock, so a damaged or
hand-edited lock is refused before anything is submitted.

## Next

- [Bring your own job into the catalog](../docs/catalog-onboarding.md)
- [Deploy an entry](../docs/training-jobs.md#deploy-an-entry)
- [The run recorder (`pai-run`)](job-layer/README.md)
