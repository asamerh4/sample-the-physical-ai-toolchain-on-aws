# The PAI job catalog for EDH

The job catalog lists the PAI workloads that EDH can run: on PAI's AWS Batch queues, on a PAI EKS cluster, or on
the desktop GPU (`--local`). Every entry is typed (settings, inputs, outputs, presets, limits) and safe by
default (cheap presets, timeouts, no secrets in values). Engineers use it through `pai edh catalog` and
`pai edh run <entry>`; the EDH portal launches the same entries.

The sources are YAML files in this folder. The compiler turns them into one canonical JSON lock,
`catalog.lock.json`, which is committed. Everything else reads only the lock:

- `edh-on-aws/infra` renders the Batch job definitions and the per-entry job roles from it;
- the EKS front door renders its admission profiles from it;
- the `pai edh` CLI builds its typed flags, help and requests from it;
- the docs and the portal cards are generated from it.

A team adds its own entries in an overlay directory, without changing PAI code.

## Files

| Path | What it is |
|---|---|
| `catalog.yaml` | kind `Catalog`: image keys, named S3 read scopes, artifact kinds |
| `entries/<id>.yaml` | kind `Workload`: one built-in entry per file; the file name is the id |
| `pipelines/<id>.yaml` | kind `Pipeline`: built-in pipelines (a DAG of entries) |
| `catalog.lock.json` | the compiled lock (built-ins only); never edited by hand |
| `schema/*.schema.json` | JSON Schema (draft 2020-12) of the sources (`workload`, `catalog`, `overlay`, `pipeline`), the lock (`lock`) and the run records (`run`, `run-status`, `run-index`, `pipeline-run`, `run-plan`) |
| `examples/overlay/` | an example team overlay: `overlay.yaml` and two derived entries (documentation and tests only) |

Python: `pai/edh/catalog/` (loader, validator, compiler, presets, readiness, run ids). Reading the lock needs only
the standard library; compiling it needs PyYAML 6 or later.

## The loop

```text
edit entries/<id>.yaml
pai edh catalog validate                      schema and semantic checks; exit 9 on findings
pai edh catalog compile                       writes catalog.lock.json (commit it with the sources)
pai edh catalog compile --check               in CI: exit 9 when the committed lock is stale
pai edh admin catalog images --build --write-lock     the PAI admin: image digests for this deployment
terraform -chdir=edh-on-aws/infra apply               the PAI admin: definitions and job roles
```

`python -m pai.edh.catalog compile|validate` runs the same code without the rest of the CLI (for CI images).

## Built-in entries

| Entry | Category | Batch component | EKS | Local | Default | Maturity |
|---|---|---|---|---|---|---|
| `gpu-check` | check | `isaac-lab` | yes | yes | on | preview |
| `gpu-check-gr00t` | check | `gr00t` | — | yes | on | preview |
| `isaac-lab-ppo` | training | `isaac-lab` | yes | yes | on | preview |
| `gr00t-n17-finetune` | training | `gr00t` | yes | yes | on | preview |
| `gr00t-n17-finetune-4gpu` | training | `gr00t` (4 GPUs per instance) | yes | — | off | experimental |
| `gr00t-n16-finetune` | training | `gr00t` | yes | yes | off | experimental |
| `arena-g1-velocity-eval` | evaluation | `isaac-lab` | yes | not yet | on | preview |
| `arena-g1-dex3-eval` | evaluation | `isaac-lab` | yes | yes (AWS) | off | needs-change |
| `arena-smoke` | check | `isaac-lab` | yes | yes | on | preview |
| `cosmos3-nano-generate` | generation | — | yes | yes (AWS) | off | needs-change |

Pipelines: `g1-velocity-train-eval` (offered), `gr00t-n17-g1-train-eval` (offered once `arena-g1-dex3-eval` is
deployed).

An entry is deployed when it is on (by default, or listed in `catalog_enabled`), its image is in the image lock with
the features it needs, its compute component is deployed and it fits the component's instance type; otherwise the
deployment skips it with a reason (`off`, `needs-image`, `needs-change`, `needs-contract`, `no-component`,
`does-not-fit`, `needs-adoption-value`, `no-pool`). Maturity moves to `validated` only after an entry's live checks
pass.

## Writing an entry

Sources are YAML 1.2 core, read strictly (fail closed):

- `yes`, `no`, `on`, `off`, `y`, `n`, octal (`0755`), sexagesimal (`1:30`) and dates are refused: write `true` or
  `false`, or quote the string;
- floats are refused: quote decimal numbers (`"0.5"`);
- duplicate keys, anchors and aliases, explicit tags and multiple documents are refused;
- unknown keys at any depth are refused (`additionalProperties: false` everywhere).

The schema (`schema/workload.v1.schema.json`) documents every field. The essentials:

| Field | Meaning |
|---|---|
| `id`, `version` | `^[a-z][a-z0-9-]{1,30}[a-z0-9]$`, permanent; raise `version` whenever the compiled entry changes (the compiler refuses otherwise) |
| `title`, `summary`, `description`, `docs`, `maturity`, `maturity_note` | documentation; editing them never changes the digest |
| `image` | `{key, contract (v1 or none), requires_contract, requires_features}`; the key is one of `catalog.yaml` |
| `entrypoint` | `cmd` (the image CMD's arguments; `[]` keeps the image CMD), or `cmd_from: <repository path>#<JSON pointer>`; `entrypoint` overrides the image ENTRYPOINT through the run contract |
| `resources` | `gpus`, `vcpus` and `memory_mib` (needed for Batch), `shm_mib`, `scratch_gib`, `ulimits`, `gpu_memory_min_gib`, `rt_cores` |
| `backends` | `preferred`, `batch: {component, retry_on_host_failure}`, `eks: {pool, cpu, memory_gib}`, `local: {supported, requires_aws, min_gpu_memory_gib, collect, dev_mounts}`; `false` removes an inherited backend |
| `settings.<key>` | one environment variable each: `{env, type, default, required, help, ...}` |
| `constants.<ENV>` | fixed values; deploy-time placeholders as whole values |
| `inputs.<key>` | S3 inputs: `{format, env (or env_bucket and env_prefix), kinds, scopes, required, default, flag, derive, require, local}` |
| `outputs` | `env` (run-time templates), `local_dir`, `collect_on_failure`, `artifacts`, `metrics`, `progress` |
| `presets.<name>` | `{settings, max_runtime, expected: {duration, source}, note}`; `default_preset`, `portal_preset` |
| `limits` | `max_runtime` (at most 24 h), `startup_allowance` (5 min to 2 h), `upload_grace` |
| `secrets.<key>` | `{ref, env: <NAME>_SECRET_ID, required}`: the deployment maps `ref` to a Secrets Manager ARN; never a value |
| `produces`, `next`, `rules`, `policy` | artifact kinds made, follow-up hints, cross-setting rules, override policy |

Setting types: `string`, `integer`, `number` (decimal strings), `boolean` (`format: "01"` or `truefalse`), `enum`,
`duration` (rendered in seconds), `s3-uri`, `s3-prefix`, `sha256`.

Rules (a closed vocabulary): `divisible` (by `gpus` or an integer setting), `all-or-none`, `at-most-one`,
`at-least-one`, `requires-gpus`, `same-bucket`. Every preset must satisfy every rule; the CLI checks them again
before any EDH call.

### Placeholders

| Phase | Placeholders | Allowed in | Filled in by |
|---|---|---|---|
| Deploy | `{aws.region}`, `{outputs.bucket}`, `{records.uri}`, `{foundation.datasets_bucket}`, `{foundation.models_bucket}`, `{adoption.<name>}`, and `{project}` at the start of image repositories | constants, input defaults, scope buckets, image repositories; always the whole value | the deployment (`catalog_adoption_values` holds the `{adoption.*}` values) |
| Run | `{run.id}`, `{outputs.prefix}` (`edh-runs/<entry>/<run-id>`), `{outputs.uri}` | `outputs.env` (also a whole `{outputs.bucket}`) | the run contract in the job, the CLI in legacy mode, the EKS admission policy |
| CLI | `{settings.<key>}`, `{producer.<input>.inputs.<name>}` | `produces[].attributes`, input `derive` | the CLI |
| Pipeline | `{params.<name>}`, `{steps.<step>.outputs}` | pipeline `set` and `inputs` | the CLI |

An unresolved deploy-time placeholder never fails a deployment: an input default is dropped (the input becomes
required per run), an optional constant group is left out, and an entry with a missing required value is skipped
(`needs-adoption-value`).

### What the validator refuses

Besides the schema, the compiler checks every merged entry for:

- names: environment names that are reserved (`PAI_`, `AWS_`, `NVIDIA_`; `AWS_REGION` and `AWS_DEFAULT_REGION`
  only as constants with `{aws.region}`), constant-only names (`HF_ENDPOINT`, `HF_HUB_OFFLINE`,
  `TRANSFORMERS_OFFLINE`, `PYTHONUNBUFFERED`), secret-like names (`TOKEN`, `SECRET`, `KEY`, `PASSWORD`) outside
  `secrets`, one variable set by two things, flags that collide with each other or with run options;
- values: anything that looks like a credential, and literal account ids, Region names, ARNs, IP addresses or bucket
  names, which must be placeholders so that the catalog stays free of environment values;
- shapes: vCPUs and memory with a Batch backend, shared memory within the memory, no multi-node keys, an entrypoint
  override only with the run contract on Batch, a required secret only without an EKS backend;
- time: every preset between 60 s and the entry's limit, the upload grace below half of every preset's runtime;
- references: image keys, scopes, kinds and their attributes, `extends` (at most 2 levels, no cycles), `next`
  hooks, imports, and pipelines (a DAG, kind-compatible bindings, rules that hold statically);
- budgets: the largest request environment of each backend within 4096 bytes of JSON, the run contract within
  2048 bytes;
- canonical form: ASCII strings, integers only, no control characters other than newline and tab.

Findings name the file, the line and the JSON pointer, and never quote a value that looks like a secret.

## `extends` and team overlays

`extends: <parent>` derives an entry: maps merge recursively, lists replace, a backend set to `false` is removed,
and the child sets `id`, `version` and `title` itself. The merged entry is validated in full.

A team overlay is a directory with `overlay.yaml` (kind `Overlay`), `entries/<id>.yaml` and `pipelines/<id>.yaml`:

```yaml
apiVersion: pai.edh/job-catalog-v1
kind: Overlay
requires_base_digest: "sha256:<64 hex>"   # optional: refuse another built-in catalog
disable: [gr00t-n17-finetune-4gpu]        # built-ins this team never deploys
images: {}                                # extra or replaced image keys
scopes:
  team-datasets: {bucket: "{adoption.team_datasets_bucket}", prefix: "robots/"}
```

```text
pai edh catalog compile --overlay <dir> --out <dir>/catalog.lock.json
```

writes the team's effective lock (built-ins plus overlay, minus disabled entries). The team points
`edh.catalog.lock` in `config.json` (CLI) and `catalog_lock_path` (Terraform) at it. Overlay entries cannot reuse a
built-in id; derive them with `extends`. See `examples/overlay/`, and
[`docs/catalog-onboarding.md`](../docs/catalog-onboarding.md) for a tested walkthrough from the first YAML file to the
first run.

The CLI finds the lock in this order: `PAI_EDH_CATALOG_LOCK`, then `edh.catalog.lock` (relative to the folder of
`config.json`), then this folder's `catalog.lock.json`. A configured lock that does not exist is an error, never a
silent fallback. Overlays for `compile` come from `--overlay`, else `PAI_EDH_CATALOG_OVERLAYS`, else
`edh.catalog.overlays`.

## The lock

`catalog.lock.json` (schema `pai.edh/job-catalog-lock-v1`) holds, per entry:

- `compiled`: the normalized entry: `extends` merged, imports done, every default filled in, documentation texts
  removed, plus `order` (the source order of settings, inputs, presets and constants) and `derived` (runtimes in
  seconds, the portal preset's environment, input defaults, environment names, adoption values, and the run-contract
  template with `{records.uri}` and `{outputs.bucket}` for the deployment to fill in);
- `digest`: `sha256` of the canonical JSON of `compiled` (sorted keys, no spaces, ASCII, `<`, `>` and `&` escaped
  as Terraform's `jsonencode` does), so Terraform can recompute it and refuse a hand-edited lock;
- `marker`: `v1/<version>/<first 12 hex of the digest>`, the `PAI_CATALOG` value of the deployed definition; the
  CLI compares it to show drift between a checkout and the deployment;
- `docs`: the documentation texts; `origin` (`builtin` or `overlay`); `extends`.

`catalog_digest` is `sha256` over the sorted lines `<id>:<digest>` of all entries and pipelines plus lines for the
image keys, scopes and kinds. `min_cli_version` is the oldest CLI that understands the lock; an older CLI refuses
it ("this catalog needs pai X or later"). `job-catalog-v1` grows only by optional fields, and a field added later
is written to `compiled` only when a source sets it, so existing digests stay stable.

The CLI verifies every digest when it loads the lock, so a damaged or hand-edited lock is refused before anything
is submitted.

## Run ids and where outputs land

A run id is `<entry>-<yymmdd>-<hhmmss>-<4 hex>` (UTC), at most 51 characters, and is also the job name. Outputs land
in `s3://<checkpoints-bucket>/edh-runs/<entry>/<run-id>/` on every backend (kept 14 days; `pai edh runs keep` copies
them to the versioned models bucket). Portal runs on AWS Batch get `<entry>-j<12 hex of the job id>`. The run
records (`run.json`, `status.json`, logs, an index) live in the PAI run-records bucket under
`v1/runs/<entry>/<run-id>/`, `v1/logs/<entry>/<run-id>/` and `v1/index/<yyyy-mm>/<entry>/<run-id>.json`.
