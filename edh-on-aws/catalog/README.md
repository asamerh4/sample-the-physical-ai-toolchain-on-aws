# EDH Catalog jobs

EDH Catalog jobs are the ready-made jobs that engineers start through EDH with `pai edh run <entry>`, on AWS Batch or
Amazon EKS. `--local` runs the same image on the GPU of the engineer's own machine. This folder holds the jobs'
sources, the team overlays that add a team's own jobs, and the compiled lock. Engineers who only want to run a job
start with [the tutorials](../docs/tutorials/README.md).

Each job is one entry: a typed YAML file with settings, inputs, outputs, presets and limits, and `<entry>` in
commands is its id. A preset is a size, for example `smoke` for a short test and `full` for a real run. Entries are
safe by default, with cheap default presets, time limits and no secrets in values. Local runs and launches from the
EDH portal are not tested live.

`pai edh catalog compile` turns the YAML sources into one committed JSON lock, `catalog.lock.json`, and everything
else reads only the lock. `edh-on-aws/infra` renders from it the job definitions, one job role per entry, and the
job profiles for Amazon EKS. Those profiles are its output `catalog_eks_profiles`, which `edh-on-aws/eks` takes as
`catalog_profiles_json`. The `pai` CLI builds its flags, help and requests from the lock, and also the portal card
(`pai edh catalog show <entry> --portal`) and `pai edh tree`.

A team adds its own jobs in an overlay, without changing the PAI Toolchain's code. The lists on this page are
written by hand, and `pai edh catalog --all` prints the current list.

## The built-in jobs

Each job declares the backends it runs on. For AWS Batch, the compute it uses is in parentheses.

<!-- cosmos-status -->
Local runs are not tested live, and on Amazon EKS only `gpu-check` and `cosmos3-nano-generate` are.

These six are on by default:

- `gpu-check` checks that a job gets a GPU, and prints the GPU and CUDA version. Batch (`isaac-lab`), EKS, local.
- `gpu-check-gr00t` runs the same check on the GR00T compute. Batch (`gr00t`), local.
- `isaac-lab-ppo` trains a policy with Isaac Lab PPO. By default a G1 humanoid learns to walk. Batch (`isaac-lab`),
  EKS, local. The task `Isaac-Lift-Cube-Franka-v0` fails with its image.
- `gr00t-n17-finetune` fine-tunes NVIDIA GR00T N1.7 on a LeRobot v2 dataset. Batch (`gr00t`), EKS, local. The full
  fine-tune is not tested live.
- `arena-smoke` runs one Isaac Lab Arena episode with cameras, to prove rendering. Batch (`isaac-lab`), EKS, local.
  It keeps logs only, because its image has no run recorder.
- `arena-g1-velocity-eval` scores a G1 walking policy in Isaac Lab Arena. Batch (`isaac-lab`), EKS. It writes no
  run record yet.

These four are off by default:

- `arena-g1-dex3-eval` scores a GR00T G1 Dex3 checkpoint in Arena. Batch (`isaac-lab`), EKS, local. It is not
  available yet, because it needs an image with the `arena-dex3-io=v2` feature. That image label,
  `ai.pai.feature.arena-dex3-io=v2`, marks the explicit-input and results-upload change to the image's
  `arena_g1_eval.sh`.
- `gr00t-n16-finetune` fine-tunes NVIDIA GR00T N1.6. Batch (`gr00t`), EKS, local. It needs the N1.6 image under a
  unique `n16-<commit>` tag (12 hex characters), and it is not tested live.
- `gr00t-n17-finetune-4gpu` runs the N1.7 fine-tune on one 4-GPU instance. Batch (`gr00t`), EKS (`gpu-4x` pool). It
  needs GR00T compute with 4 or more GPUs per instance, and it is not tested live.
- `cosmos3-nano-generate` generates a video clip with Cosmos 3 Nano. EKS, local. It needs the job image and the
  staged weights, described in [the Cosmos job image](images/cosmos3-job/README.md).

Maturity, which `pai edh catalog` prints, is the entry's own label: `validated`, `preview`, `experimental`,
`needs-change` or `deprecated`. It is not the live-test record.

Pipelines chain jobs, and AWS Batch keeps their order. Neither built-in pipeline is tested live:

- `g1-velocity-train-eval` trains `isaac-lab-ppo` on the G1 task, then scores it with `arena-g1-velocity-eval`.
- `gr00t-n17-g1-train-eval` fine-tunes on G1 Dex3 data, then gates the result with `arena-g1-dex3-eval`. It is
  offered once that job is deployed.

## Why the deployment skips a job

The apply deploys a job only when it is on, its image is in the image lock with the features it needs, and its
compute is deployed and fits it. The image lock is the list of exact image versions your jobs run. Otherwise the
apply skips the job with a reason, and does not fail.

This output shows each job's state and what to do. It is not tested live:

```bash
terraform -chdir=edh-on-aws/infra output catalog_front_door
```

The reasons, and what to do about each:

- `off`: the job is not in `catalog_enabled`, or it is off by default and that list is not set. List it in
  `catalog_enabled` in `edh-on-aws/infra`. The list replaces the default set, so name every job you want.
- `needs-image`: its image is not in the image lock. Run
  `pai edh admin catalog images <entry> --build --write-lock`.
- `needs-change`: the locked image lacks a feature that the job requires. Rebuild the image with that feature, then
  lock it again.
- `needs-contract`: on Batch, the job needs the run recorder, and its locked image has none. Run
  `pai edh admin catalog images <entry> --build --write-lock`.
- `needs-adoption-value`: a value that only you can supply is missing, such as an `{adoption.*}` value, a required
  secret or the outputs bucket. Set what the output names: `catalog_adoption_values`, `catalog_secrets` or
  `catalog_buckets`.
- `no-component`: on Batch, the job's compute component has no queue for EDH. Apply the component with
  `enable_batch = true`, then `edh-on-aws/infra`.
- `does-not-fit`: on Batch, the job does not fit the compute's instance type. Choose a larger instance type for the
  component.
- `no-pool`: on EKS, the pool that the job names is not defined. Add the pool to `gpu_pools` in `edh-on-aws/eks`.

Name the job when you lock its image, because without ids the command locks only the images of the jobs that are on
by default. Add `--project-name <project_name>` when your `project_name` is not `physical-ai`. After each fix, apply
`edh-on-aws/infra` again. The [training guide](../docs/training-jobs.md#deploy-an-entry) walks through a deployment.

## Change a job and deploy it

The checks and the compile run offline, without AWS or EDH. Locking the images and the deployment need AWS
credentials.

1. Edit `entries/<id>.yaml`. Raise its `version` whenever the compiled entry changes, or the compiler refuses it.

2. Check the sources. The command prints `ok`, or the findings and exit code 9:

   ```bash
   pai edh catalog validate
   ```

3. Write the lock, and commit it with the sources. The command prints `wrote <lock> (<digest>)`:

   ```bash
   pai edh catalog compile
   ```

4. Lock the images. `<entry_ids>` is one or more job ids, and [the run recorder](job-layer/README.md) explains what
   the command adds to each image:

   ```bash
   pai edh admin catalog images <entry_ids> --project-name <project_name> \
     --build --write-lock
   ```

5. Deploy:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

`pai edh catalog compile --check` writes nothing and exits 9 when the committed lock is stale. The unit tests run the
same check. `python -m pai.edh.catalog` runs `compile` and `validate` without the rest of the CLI, for CI images.

## `extends` and team overlays

`extends: <parent>` derives an entry from another. Maps merge recursively, lists replace, and a backend set to
`false` is removed. The child sets `id`, `version` and `title`, and the merged entry is validated in full. Overlay
entries cannot reuse a built-in id, so derive them with `extends`.

A team overlay is a folder in the team's repository with `overlay.yaml` (kind `Overlay`), `entries/<id>.yaml` and
`pipelines/<id>.yaml`. `<dir>` below stands for that folder. [`examples/overlay/`](examples/overlay/) holds an
example, and [Bring your own job into the catalog](../docs/catalog-onboarding.md) walks through a team job.

1. Write `<dir>/overlay.yaml`:

   ```yaml
   apiVersion: pai.edh/job-catalog-v1
   kind: Overlay
   requires_base_digest: "sha256:<64 hex>"   # optional: refuse another built-in catalog
   disable: [gr00t-n17-finetune-4gpu]        # built-ins this team never deploys
   images: {}                                # extra or replaced image keys
   scopes:
     team-datasets: {bucket: "{adoption.team_datasets_bucket}", prefix: "robots/"}
   ```

2. Check the overlay:

   ```bash
   pai edh catalog validate --overlay <dir>
   ```

3. Compile the team's lock: the built-ins plus the overlay, minus the disabled entries.

   ```bash
   pai edh catalog compile --overlay <dir> --out <dir>/catalog.lock.json
   ```

4. Point Terraform at that lock in `edh-on-aws/infra`, with a path that is absolute or relative to the folder
   Terraform runs in, then apply `edh-on-aws/infra`:

   ```hcl
   catalog_lock_path = "<dir>/catalog.lock.json"
   ```

5. Point the CLI at the same lock:

   ```bash
   export PAI_EDH_CATALOG_LOCK=<dir>/catalog.lock.json
   ```

   `edh.catalog.lock` in the repository's `config.json` does the same, but is not tested live.

The CLI finds the lock in this order: `PAI_EDH_CATALOG_LOCK`, then `edh.catalog.lock` (relative to the folder of
`config.json`), then this folder's `catalog.lock.json`. A configured lock that does not exist is an error, never a
silent fallback.

One command is the exception: `pai edh admin catalog images` ignores `PAI_EDH_CATALOG_LOCK`, so pass a team's lock to
it with `--lock <dir>/catalog.lock.json`. `compile` takes overlays from `--overlay`, else
`PAI_EDH_CATALOG_OVERLAYS`, else `edh.catalog.overlays`.

## Run ids and where outputs land

A run id is `<entry>-<yymmdd>-<hhmmss>-<4 hex>` in UTC, at most 51 characters, and also the job name. Portal runs on
AWS Batch get `<entry>-j<12 hex of the job id>`. The layout is the same on every backend:

- Outputs, kept 14 days: `s3://<checkpoints-bucket>/edh-runs/<entry>/<run id>/`.
- What the run recorder saves after a failure or at the time limit:
  `s3://<checkpoints-bucket>/edh-runs/<entry>/<run id>/partial/`.
- Kept copies, versioned, from `pai edh runs keep`: `s3://<models-bucket>/edh-runs/<entry>/<run id>/`. Keeping a
  copy is not tested live.
- The run record, `run.json`, `status.json` and `heartbeat.json`: `s3://<records-bucket>/v1/runs/<entry>/<run id>/`.
- Redacted logs: `s3://<records-bucket>/v1/logs/<entry>/<run id>/`.
- The index record: `s3://<records-bucket>/v1/index/<yyyy-mm>/<entry>/<run id>.json`.

## Write an entry

Sources are YAML 1.2 core, read strictly. The compiler refuses anything another YAML tool could read differently:

- `yes`, `no`, `on`, `off`, `y`, `n`, octal (`0755`), sexagesimal (`1:30`) and dates. Write `true` or `false`, or
  quote the string.
- Floats. Quote decimal numbers (`"0.5"`).
- Duplicate keys, anchors and aliases, explicit tags, and more than one document.
- Unknown keys at any depth.

The schema [`schema/workload.v1.schema.json`](schema/workload.v1.schema.json) documents every field. The essentials:

- `id` and `version`: the id matches `^[a-z][a-z0-9-]{1,30}[a-z0-9]$` and is permanent. Raise `version` when the
  compiled entry changes.
- `title`, `summary`, `description`, `docs`, `maturity` and `maturity_note`: documentation. Editing them never
  changes the digest.
- `enabled_by_default`: whether the deployment includes the job when `catalog_enabled` is not set.
- `image`: `{key, contract (v1 or none), requires_contract, requires_features}`. The key is one of `catalog.yaml`.
- `entrypoint`: `cmd`, the image CMD's arguments (`[]` keeps it), or `cmd_from`. `entrypoint` replaces the
  ENTRYPOINT through the run recorder.
- `resources`: `gpus`, `vcpus` and `memory_mib` (needed for Batch), `shm_mib`, `scratch_gib`, `ulimits`,
  `gpu_memory_min_gib` and `rt_cores`.
- `backends`: `preferred`, `batch`, `eks` and `local`. `false` removes an inherited backend.
- `settings.<key>`: one environment variable each, `{env, type, default, required, help, ...}`.
- `constants.<ENV>`: fixed values, with deploy-time placeholders only as whole values.
- `inputs.<key>`: S3 inputs, `{format, env, kinds, scopes, required, default, flag, derive, require, local}`.
- `outputs`: `env` (run-time templates), `local_dir`, `collect_on_failure`, `artifacts`, `metrics` and `progress`.
- `presets.<name>`: `{settings, max_runtime, expected, note}`, plus `default_preset` and `portal_preset`.
- `limits`: `max_runtime` (at most 24 h), `startup_allowance` (5 min to 2 h) and `upload_grace`.
- `secrets.<key>`: `{ref, env: <NAME>_SECRET_ID, required}`. The deployment maps `ref` to a Secrets Manager ARN.
- `produces`, `next`, `rules` and `policy`: the artifact kinds made, follow-up hints, cross-setting rules and the
  override policy.

Setting types are `string`, `integer`, `number` (decimal strings), `boolean`, `enum`, `duration`, `s3-uri`,
`s3-prefix` and `sha256`. Rules come from a closed list: `divisible`, `all-or-none`, `at-most-one`, `at-least-one`,
`requires-gpus` and `same-bucket`. Every preset must satisfy every rule, and the CLI checks them again before any EDH
call.

### Placeholders

Placeholders are filled in at four points:

- At deploy time, the deployment fills `{aws.region}`, `{outputs.bucket}`, `{records.uri}`,
  `{foundation.datasets_bucket}`, `{foundation.models_bucket}`, `{adoption.<name>}` and `{project}` in image
  repositories. `{adoption.*}` values come from `catalog_adoption_values`. These placeholders are allowed in
  constants, input defaults, scope buckets and image repositories, always as the whole value.
- At run time, the run recorder, the CLI in legacy mode or the EKS admission policy fills `{run.id}`,
  `{outputs.prefix}` and `{outputs.uri}` in `outputs.env`.
- The CLI fills `{settings.<key>}` and `{producer.<input>.inputs.<name>}` in `produces[].attributes` and in an
  input's `derive`.
- For pipelines, the CLI fills `{params.<name>}` and `{steps.<step>.outputs}` in a pipeline's `set` and `inputs`.

An unresolved deploy-time placeholder never fails a deployment. An input default is dropped, so the input becomes
required per run. An optional constant group is left out. A job that misses a required value is skipped
(`needs-adoption-value`).

### What the validator refuses

Besides the schema, the compiler checks every merged entry. It refuses:

- Reserved names: environment names that start with `PAI_`, `AWS_` or `NVIDIA_`, except `AWS_REGION` and
  `AWS_DEFAULT_REGION` as constants with `{aws.region}`.
- Other names: `HF_ENDPOINT`, `HF_HUB_OFFLINE`, `TRANSFORMERS_OFFLINE` and `PYTHONUNBUFFERED` other than as
  constants, secret-like names (`TOKEN`, `SECRET`, `KEY`, `PASSWORD`) outside `secrets`, one variable set twice, and
  colliding flags.
- Values: anything that looks like a credential, and literal account ids, Regions, ARNs, IP addresses or buckets. Use
  placeholders, so that the catalog holds no environment values.
- Shapes: a Batch backend without vCPUs and memory, shared memory above the memory, and multi-node keys. Also an
  entrypoint override on Batch without the run recorder, and a required secret with an EKS backend.
- Time: a preset under 60 s or above the entry's limit, and an upload grace of half a preset's runtime or more.
- References: unknown image keys, scopes, kinds or attributes, `extends` deeper than 2 levels or in a cycle, and
  broken `next` hooks, imports or pipelines.
- Budgets: a request environment above 4096 bytes of JSON, and a run recorder contract above 2048 bytes.
- Non-canonical values: non-ASCII strings, non-integer numbers, and control characters other than newline and tab.

Findings name the file, the line and the JSON pointer, and never quote a value that looks like a secret.

## Files

- `catalog.yaml`, kind `Catalog`: image keys, named S3 read scopes and artifact kinds.
- `entries/<id>.yaml`, kind `Workload`: one built-in entry per file. The file name is the id.
- `pipelines/<id>.yaml`, kind `Pipeline`: the built-in pipelines, each a DAG of entries.
- `catalog.lock.json`: the compiled lock of the built-ins, never edited by hand.
- `schema/*.schema.json`: JSON Schema of the sources, the lock and the run records.
- `examples/overlay/`: an example team overlay with two derived entries.
- `job-layer/`: [the run recorder](job-layer/README.md), the small layer that
  `pai edh admin catalog images --build` adds to catalog images.

The Python code is in `pai/edh/catalog/`. Reading the lock needs only the standard library, and compiling it needs
PyYAML 6 or later.

## The lock

`catalog.lock.json`, with the schema `pai.edh/job-catalog-lock-v1`, holds four things per entry:

- `compiled`: the normalized entry, with `extends` merged, every default filled in and the documentation removed. It
  adds `order`, the source order of settings, inputs, presets and constants, and `derived`, the values the deployment
  needs, such as runtimes in seconds and the run recorder's contract template.
- `digest`: the `sha256` of the canonical JSON of `compiled`, which Terraform can recompute to refuse a hand-edited
  lock.
- `marker`: `v1/<version>/<first 12 hex of the digest>`, the `PAI_CATALOG` value of the deployed definition. It shows
  drift between a checkout and the deployment.
- `docs`, `origin` (`builtin` or `overlay`) and `extends`.

`catalog_digest` covers all entries, pipelines, image keys, scopes and kinds. `min_cli_version` is the oldest CLI
that understands the lock, and an older CLI refuses it. New schema fields are optional and written only when a source
sets them, so existing digests stay stable.

The CLI verifies every digest when it loads the lock, so a damaged or hand-edited lock is refused before anything is
submitted.
