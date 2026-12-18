# The run contract (`pai-run`) and the job layer

Every image of the training-job catalog gets one small extra layer: the run contract. It makes sure that each run
leaves a record, keeps its logs and keeps its outputs when it fails, on every launch path: the `pai edh` CLI, the
EDH portal, pipelines and local runs. It needs no change to the image's own entrypoint, and it never blocks a run
because of its own failure.

This folder holds the layer's files. The PAI administrator appends them to the images with
`pai edh admin catalog images --build` (see [Building the layer](#building-the-layer)).

| File | What it is |
|---|---|
| [`pai_run.py`](pai_run.py) | The wrapper. Python standard library only; Python 3.8 or later |
| [`pai-run.sh`](pai-run.sh) | The template of the POSIX `sh` shim `/usr/local/lib/pai/pai-run`, the new ENTRYPOINT of a layered image |
| [`Containerfile`](Containerfile) | The template of the Podman and Docker fallback builder. It declares the base image's `CMD` again |
| [`buildspec.yml`](buildspec.yml) | Runs `pai edh admin catalog images --build --write-lock` in AWS CodeBuild (optional) |

## What a layered image contains

The layer adds three files and changes the image configuration. Nothing else in the image changes.

| Path | Mode | Content |
|---|---|---|
| `/usr/local/lib/pai/pai-run` | 0755 | The shim: the image key's Python and the base image's ENTRYPOINT are written into it |
| `/usr/local/lib/pai/pai_run.py` | 0644 | The wrapper |
| `/etc/pai/entrypoint.json` | 0644 | The base image's `Entrypoint`, `Cmd`, `WorkingDir` and `User` |

The new configuration has `ENTRYPOINT ["/usr/local/lib/pai/pai-run"]`, the base image's `CMD` unchanged, and four
labels:

| Label | Value |
|---|---|
| `ai.pai.run-contract` | `v1` |
| `ai.pai.run-contract.build` | 8 hex characters: the SHA-256 of `pai_run.py`, the shim template and the Python path in the shim |
| `ai.pai.base-digest` | The digest of the base image, `sha256:<64 hex>` |
| `ai.pai.base-tag` | The base image's tag |

## How the shim starts a run

- **Without `PAI_RUN_CONTRACT`** (SageMaker, a plain `docker run`, any other tool) the shim runs the base image's
  original ENTRYPOINT at once, with the same arguments. The image behaves exactly as it did before the layer.
- **With `PAI_RUN_CONTRACT`** the shim starts `pai_run.py` in the first Python that works: the image key's `python`
  from `catalog.yaml`, then `python3` on `PATH`, then `/usr/bin/python3`. It always starts Python isolated (`-I`), so
  the image's `PYTHONPATH` and `PYTHONHOME` cannot change the wrapper.
- **When no Python works**, the shim prints `PAI_RUN_DEGRADED no usable python` and runs the original ENTRYPOINT.
  The job still runs, without the contract.

Every step that starts a program is an `exec`, so on Amazon EKS and in local runs `pai-run` is process 1. There it
forwards signals to the workload and reaps orphaned processes. On AWS Batch the job definitions turn on
`initProcessEnabled`, so Docker's init process does that.

The workload is the contract's `entrypoint` when the entry sets one, else the original ENTRYPOINT, followed by the
arguments that `pai-run` received: the job definition's `command`, the Kubernetes `args`, or the image's `CMD`. The
images' own dispatchers keep working unchanged: Isaac Lab's `batch-train` on `PATH`, the GR00T entrypoints that
look at their first argument, and the Arena scripts in `CMD` or ENTRYPOINT.

## What `pai-run` does for every run

1. **Run id.** `PAI_RUN_ID` when it is set (the CLI always sets it). On EKS, the Job name (`PAI_EDH_JOB`). On AWS
   Batch portal runs, `<entry>-j<first 12 hex characters of the Batch job id>`, which stays the same across retry
   attempts. Otherwise a new id, `<entry>-<yymmdd>-<hhmmss>-<4 hex>`. A run id has lower-case letters, digits and
   `-`, at most 51 characters. The workload sees the final id in `PAI_RUN_ID`.
2. **Owner.** On AWS Batch, `batch:DescribeJobs` on its own job gives the EDH owner tag `edh:JobOwner` (verified),
   the job name, the definition revision and the attempt timeout. When that call answers, a `PAI_RUN_ID` that differs
   from the job name is refused. When it is denied, the owner is the claimed one, marked not verified. On EKS the
   owner is `PAI_EDH_OWNER`, which the admission policy takes from the Job's EDH owner label. Locally it is the
   operating-system user. The owner is display data and never decides access.
3. **Outputs.** It renders the entry's output variables, for example `CHECKPOINT_PREFIX: "{outputs.prefix}"`, and
   exports them to the workload. `{outputs.prefix}` is `<base>/<run id>`, `{outputs.uri}` is
   `s3://<bucket>/<prefix>`, and `{outputs.bucket}` and `{run.id}` are what they say. It also sets
   `PYTHONUNBUFFERED=1` unless the environment sets it. Local runs have no outputs bucket: then no output variable
   is set, the entrypoints skip their own uploads, and the outputs stay in the folders that the CLI mounted.
4. **Start record.** It writes `runs/<entry>/<run id>/run.json` with a conditional put (`If-None-Match: *`).
   - When the record exists, it continues only for the same AWS Batch job (a retry attempt) or the same EKS Job
     (`PAI_EDH_JOB_UID`, a replacement pod). Otherwise it prints
     `PAI_RUN_CONFLICT run id <id> is already used by another job; nothing ran` and exits 64 before the workload
     starts, so outputs are never overwritten through the contract.
   - A concurrent write (HTTP 409) is retried with backoff.
   - It writes the index record `index/<yyyy-mm>/<entry>/<run id>.json` with the state `running`. The month always
     comes from the record's `created_at`, also at the end and in retry attempts.
5. **First log line.** `PAI_RUN <run id> entry=<entry> outputs=s3://<bucket>/<prefix>/ records=s3://<records-bucket>/v1/runs/<entry>/<run id>/`.
   Portal users find their run from this line. A second line names the time budget.
6. **Workload output.** Every line of stdout and stderr goes to the same stream (CloudWatch, or the pod log) and to a
   log copy. Both copies are redacted: EDH, Hugging Face and GitHub tokens, AWS access key ids, `Authorization`
   and EDH token headers, bearer tokens, PEM blocks, and the values of secret-like keys (`token=`, `password:`,
   `"api_key": "..."` and the like).
7. **Logs.** The log copy is uploaded as append-only parts `logs/<entry>/<run id>/part-<attempt>-<00001>.log`: every
   `log_sync_seconds` (AWS Batch 300, EKS and local 60), whenever 8 MiB are buffered, and at the end. `<attempt>` is
   `AWS_BATCH_JOB_ATTEMPT` on AWS Batch and the pod name's suffix on EKS, so a retry never overwrites the parts of an
   earlier attempt. Above 2 GiB per run, one rotating part keeps the newest 8 MiB and the status records the
   truncation.
8. **Heartbeat.** At the start, every 60 s and at the end: `runs/<entry>/<run id>/heartbeat.json` with the time,
   the progress (from the entry's progress pattern), the last line and the attempt.
9. **Periodic sync.** When the entry sets `outputs.sync_interval`, the files in `collect_on_failure` are copied to
   `<prefix>/partial/` on that interval. Only files whose size or modification time changed are copied again.
10. **Soft deadline.** The run's budget T is `PAI_EDH_TIMEOUT_SECONDS` when it is set (the CLI always sets it), on
    AWS Batch at most the job's own attempt timeout. Without it (a portal run) T is the job's attempt timeout, unless
    that is exactly 86400 seconds, which is what EDH sends when the portal's Execution timeout is left empty: then T
    is the portal preset's runtime (`default_runtime_s`). T is never above the entry's cap (`max_runtime_s`).
    - The upload grace is the entry's `upload_grace_seconds`, else 10 % of T, at least 2 and at most 10 minutes, and
      never more than half of T.
    - It fires at the start + T - grace on AWS Batch (each attempt gets a fresh timeout) and locally. On EKS it fires
      at the earlier of the first pod's start + T and, for CLI runs, the submit time + T + the start-up allowance,
      minus the grace, because the Job deadline counts from the Job's creation and covers every pod.
    - It sends SIGTERM to the workload's process group, waits min(120 s, grace / 2), then sends SIGKILL. It copies
      `collect_on_failure` to `<prefix>/partial/`, writes the status `timed-out` and exits 124.
11. **Platform signal** (cancel, the hard timeout, pod deletion). It forwards SIGTERM (or SIGINT) to the workload,
    waits 20 s, flushes the logs, writes the status `cancelled` (or `timed-out` when the budget had passed) and exits
    143 (130 for SIGINT). AWS Batch sends SIGKILL about 30 s after SIGTERM, so large uploads happen only at the soft
    deadline and after a non-zero exit, never on a cancel.
12. **End.** After a non-zero exit it copies `collect_on_failure` to `<prefix>/partial/`. Always: the final log
    part; the output manifest (`<prefix>/`, at most 1000 keys with sizes); the metrics (the entry's metrics file under
    `local_dir`, or its log pattern) and the one-line result; `status.json`; the final index record. Then it exits
    with the workload's exit code, so the AWS Batch and EKS states stay true.

`collect_on_failure` paths are absolute. A file `/tmp/checkpoints/run/model_9.pt` lands at
`<prefix>/partial/tmp/checkpoints/run/model_9.pt`. Symbolic links are never followed, and the newest files go
first.

## How a run ends

| Exit code | State in `status.json` | When |
|---|---|---|
| The workload's code | `succeeded` (0) or `failed` | The normal case. A workload killed by signal N exits 128 + N; SIGKILL is reported with kind `oom` |
| 64 | (none written) | The run id belongs to another job, `PAI_RUN_ID` differs from the AWS Batch job name, an AWS Batch array child (`PAI_RUN_REFUSED array jobs are not supported for catalog entries; leave Array size empty`), or an invalid run id. Nothing ran |
| 124 | `timed-out` | The soft deadline was reached; the outputs were copied to `partial/` |
| 143 (130) | `cancelled`, or `timed-out` after the budget | Stopped by the platform with SIGTERM (SIGINT) |
| 126, 127 | `failed` | The workload's command is not executable or does not exist |

The CLI maps a failed run to its own exit code 10 with an error kind.

## The records

The records location comes from the contract: `s3://<records-bucket>/v1` for cloud runs, or `file://<folder>` for
local runs. The records always live in a folder named after the layout version, `v1`, which `pai-run` adds when the
location does not end in it: a local run's records are in `<run folder>/record/v1/`. Below `v1/` the layout is the
same everywhere:

| Key | Written | Content |
|---|---|---|
| `runs/<entry>/<run id>/run.json` | Once, with a conditional put | `pai.edh.run/v1`: entry, settings (the `record_env` variables, redacted), backend, owner, source (`cli`, `portal`, `pipeline` or `local`), outputs, `created_at` |
| `runs/<entry>/<run id>/status.json` | At the start, then at the end | `pai.edh.run-status/v1`: state, exit code, kind, reason, attempt (AWS Batch), timings, budget (seconds, source, grace), outputs (manifest, `partial`), metrics (scalars), result, logs, wrapper |
| `runs/<entry>/<run id>/heartbeat.json` | At the start, every 60 s and at the end | `pai.edh.run-heartbeat/v1`: time, attempt (the pod suffix on EKS), progress, last line |
| `logs/<entry>/<run id>/part-<attempt>-<00001>.log` | Append-only | The redacted output |
| `index/<yyyy-mm>/<entry>/<run id>.json` | At the start and at the end | `pai.edh.run-index/v1`: state, owner, source, times, result, outputs URI |

The entry's job role may write only its own prefixes: `runs/<entry>/*`, `logs/<entry>/*` and
`index/*/<entry>/*` in the records bucket, and `edh-runs/<entry>/*` in the outputs bucket. `pai-run` reads only
`runs/<entry>/<run id>/run.json` back, after a conditional put found it.

## The variables

| Variable | Set by | Meaning |
|---|---|---|
| `PAI_RUN_CONTRACT` | The job definition (AWS Batch), the admission policy (EKS), the CLI (local) | The contract, compact JSON (below) |
| `PAI_RUN_ID` | The CLI | The run id. Absent for portal runs |
| `PAI_RUN_META` | The CLI | At most 1024 bytes of JSON: `cli`, `git`, `dirty`, `preset`, `parents`, `pipeline`, `step`, `label`, `by` (the claimed EDH user), `submitted` (the UTC time of the submit), `rerun_of` |
| `PAI_EDH_TIMEOUT_SECONDS` | The CLI, always; a portal user, optionally | The run's maximum runtime in seconds |
| `PAI_EDH_PROFILE`, `PAI_CATALOG`, `PAI_BACKEND` | The job definition or the admission policy | The entry id; `v1/<entry version>/<12 hex of the entry digest>`; `batch`, `eks` or `local` |
| `PAI_EDH_JOB`, `PAI_EDH_OWNER`, `PAI_EDH_JOB_UID` | The EKS admission policy | The Job name, its EDH owner, and the Job's UID (the identity for the run-id check) |
| `AWS_BATCH_JOB_ID`, `AWS_BATCH_JOB_ATTEMPT`, `AWS_BATCH_JOB_ARRAY_INDEX` | AWS Batch | Users cannot set `AWS_BATCH_*` names |

`pai-run` sets `PAI_RUN_ID`, the output variables, `PYTHONUNBUFFERED` and `PAI_RUN_ACTIVE` for the workload.
`PAI_RUN_ACTIVE` keeps a nested `pai-run` from wrapping the workload a second time.

## `PAI_RUN_CONTRACT`

Terraform renders it into each job definition from the catalog lock; the EKS admission policy injects the same
document; the CLI builds it for local runs. Unknown fields are ignored. A document that is not valid JSON, or whose
`v` is not 1, makes `pai-run` print `PAI_RUN_DEGRADED` and run the workload without the contract.

```json
{"v": 1,
 "entry": "isaac-lab-ppo",
 "records": "s3://<records-bucket>/v1",
 "outputs": {"bucket": "<checkpoints-bucket>", "base": "edh-runs/isaac-lab-ppo",
             "env": {"CHECKPOINT_BUCKET": "{outputs.bucket}", "CHECKPOINT_PREFIX": "{outputs.prefix}"},
             "local_dir": "/tmp/checkpoints"},
 "collect_on_failure": ["/tmp/checkpoints"],
 "observe": {"progress": "Learning iteration\\s+(?P<current>[0-9]+)/(?P<total>[0-9]+)",
             "metrics": {"log_pattern": "Mean reward:\\s+(?P<mean_reward>-?[0-9.]+)", "file": null, "format": null,
                         "result": "iteration {current}/{total}, mean reward {mean_reward}"}},
 "record_env": ["TASK", "NUM_ENVS", "MAX_ITERATIONS", "FRAMEWORK"],
 "entrypoint": null,
 "log_sync_seconds": 300,
 "sync_interval_seconds": null,
 "upload_grace_seconds": null,
 "max_runtime_s": 28800,
 "default_runtime_s": 1800,
 "startup_s": 900}
```

| Field | Meaning |
|---|---|
| `entry` | The catalog entry id |
| `records` | `s3://<bucket>/v1`, `file://<absolute folder>`, or null (no records); the `v1` folder is added when missing |
| `outputs.bucket`, `outputs.base` | Where the run's outputs go: `s3://<bucket>/<base>/<run id>/`. No bucket (a local run, or a placeholder that was never filled in): no output variables |
| `outputs.env` | Output variables with the run-time placeholders `{outputs.bucket}`, `{outputs.prefix}`, `{outputs.uri}` and `{run.id}` |
| `outputs.local_dir` | Where the workload writes before its own upload; the metrics file is read there |
| `sync_interval_seconds` | Seconds between periodic copies of `collect_on_failure` to `partial/` (the entry's `outputs.sync_interval`); null for none |
| `collect_on_failure` | Absolute paths copied to `partial/` after a non-zero exit and at the soft deadline |
| `observe.progress` | A regular expression with the groups `current` and `total` (or `{"log_pattern": ..., "unit": ...}`) |
| `observe.metrics` | `file` (relative to `local_dir`) with `format` `json`, `csv` or `json-lines`, or a `log_pattern` with named groups (with `format: json-lines`, the group `json` holds a JSON object); `result` is a template over the groups, the progress and the file's top-level keys |
| `record_env` | Variables whose values go into the record's `settings`, redacted |
| `entrypoint` | Replaces the image ENTRYPOINT for the workload, on every backend; null keeps the original |
| `log_sync_seconds` | Seconds between log parts; null for the backend's default |
| `upload_grace_seconds` | Seconds before the end of the budget at which the workload is stopped; null for the default rule |
| `max_runtime_s`, `default_runtime_s`, `startup_s` | The entry's cap, the portal preset's runtime, and the start-up allowance (EKS deadline) |

## Building the layer

The PAI administrator runs this with AWS credentials once per image version, before
`terraform -chdir=edh-on-aws/infra apply`. It is part of deploying the catalog, not of the EDH side's one-time
setup.

```bash
pai edh admin catalog images                            # what ECR holds now, read only
pai edh admin catalog images --build --write-lock       # layer what needs it and write the image lock
pai edh admin catalog images isaac-lab-ppo --build --write-lock   # one entry (or an image key)
pai edh admin catalog images --build --dry-run          # show the plan; push and write nothing
terraform -chdir=edh-on-aws/infra apply
```

- **Which images.** Without ids, every image key of the entries that are on by default. With ids, the keys of those
  entries (or the named image keys). `--project-name` (default `physical-ai`, Terraform's `project_name`) fills
  `{project}` in the repositories. `--repository KEY=REPO` and `--tag KEY=TAG` override them, for example
  `--repository gr00t-training-n16=physical-ai/groot-training` for the repository name of PAI's CDK setup.
- **Which tag.** The catalog's exact `tag`, or the newest pushed tag that matches its `tag_pattern`. The moving tag
  `latest` is never used. The image must be linux/amd64; from a manifest list, linux/amd64 is chosen.
- **The layered tag.** `<base tag>-pairun1-<build>-<first 8 hex of the base digest>`, at most 123 characters. PAI's
  image builds push the same base tags again (for example `3.0.0-beta2-g1`), so the base digest in the tag gives a
  rebuilt base image its own layered tag instead of moving an old one.
- **Never moving a tag.** An existing layered tag whose label `ai.pai.base-digest` names the same base image is
  reused. One that names another base image is refused (exit 8). The command never moves a tag and never deletes an
  image.
- **Images without the contract.** Entries with contract `none` lock the base image as it is. A base image that
  already carries `ai.pai.run-contract=v1` is locked as it is too. Without `--build`, an image that has no layer for
  the current `pai-run` keeps an older layer of the same base image, or the image the previous lock named; else the
  base image is locked with contract `none` and a warning names the command to run.
- **Builders.** `registry` (the default) appends the layer inside Amazon ECR with the ECR API: it uploads only the
  blobs that ECR does not have, writes the new configuration and puts a manifest of the base image's type (Docker v2
  schema 2 or OCI). Nothing is pulled, so it takes seconds, and the base image's layers stay shared. `podman` and
  `docker` build the rendered [`Containerfile`](Containerfile) `FROM <repository>@<base digest>` for linux/amd64 and
  push the layered tag. They pull the base image (16 to 30 GB for PAI's images). The ECR password reaches the runtime
  only in an owner-only temporary auth file, removed right afterwards.
- **Checks.** The registry builder cannot run the image. The first catalog job of an image is the live proof: run
  `pai edh run gpu-check` (and `gpu-check-gr00t`), or the self-test below, once per image key.

### Permissions

The PAI administrator needs read and push on the catalog repositories only:

- `ecr:GetAuthorizationToken` (no resource-level form; the Podman and Docker builders);
- `ecr:DescribeRepositories`, `ecr:DescribeImages`, `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`,
  `ecr:BatchCheckLayerAvailability` and `ecr:GetLifecyclePolicy`;
- with `--build`: `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` and `ecr:PutImage`.

No EDH token is used.

### The image lock

`--write-lock [FILE]` writes `edh-on-aws/infra/catalog-images.auto.tfvars.json` (or FILE), which Terraform reads as
the variable `catalog_images`. Every `uri` is pinned by digest. The contract and the features come from the image
labels `ai.pai.run-contract` and `ai.pai.feature.<name>=<value>`, never from the catalog. Keys that were not
processed, or that failed this time, keep their previous values.

```json
{
  "catalog_images": {
    "isaac-lab": {
      "base_tag": "3.0.0-beta2-g1",
      "base_uri": "111122223333.dkr.ecr.<region>.amazonaws.com/physical-ai/isaac-lab@sha256:<64 hex>",
      "contract": "v1",
      "features": [],
      "platform": "linux/amd64",
      "resolved_at": "2026-12-18T09:00:00Z",
      "tag": "3.0.0-beta2-g1-pairun1-<8 hex build>-<8 hex base digest>",
      "uri": "111122223333.dkr.ecr.<region>.amazonaws.com/physical-ai/isaac-lab@sha256:<64 hex>"
    }
  }
}
```

The file names your account's registry: never commit it (`edh-on-aws/infra/.gitignore` ignores it; the command warns
when a path is not ignored). The command prints every digest change against the previous lock, and it warns when:

- a repository has a count-based lifecycle rule. Such a rule (PAI's CDK and workshop templates keep 5 images) can
  expire a digest that a job definition pins, and jobs then fail at the image pull. Widen the rule or exclude the
  catalog's tags;
- the newest tag that matches a pattern changed since the previous lock: review that image before you apply;
- an entry needs a feature or the run contract that its locked image does not have. Terraform then leaves that
  entry undeployed and says why.

### In AWS CodeBuild

[`buildspec.yml`](buildspec.yml) runs the same command in CodeBuild, with this repository as the source, for example
right after an image build. Its role needs the permissions above; the Docker builder also needs privileged mode. The
image lock is the build artifact: copy it into `edh-on-aws/infra/` of the checkout you apply from.

## For image authors

An image works with the run contract when:

- it has `/bin/sh`;
- it has Python 3.8 or later at the image key's `python` path, as `python3` on `PATH`, or as `/usr/bin/python3`;
- that Python can import `boto3`, or the AWS CLI is on `PATH`. The conditional put of the start record needs a
  version from August 2024 or later (`IfNoneMatch` in boto3, `--if-none-match` in the AWS CLI); an older client means
  degraded mode, never an unconditional write;
- it is linux/amd64, and its ENTRYPOINT and CMD do not rely on being process 1 in a way that `pai-run` changes
  (`pai-run` forwards signals and reaps orphans).

The image's own entrypoint does not need to know about the contract. It should upload its outputs when its output
variables are set (for example `CHECKPOINT_BUCKET` and `CHECKPOINT_PREFIX`), skip the upload when they are not, and
use `PAI_RUN_ID` for local folder names when it is set.

An image may also carry the contract itself: install the three files at the paths above, set the ENTRYPOINT to
`/usr/local/lib/pai/pai-run`, keep its own command in `CMD`, and set the label `ai.pai.run-contract=v1`.
`pai edh admin catalog images` then locks it as it is. Features that entries can require are image labels
`ai.pai.feature.<name>=<value>`.

### Self-test

`pai-run --self-test` (as the only argument) checks the Python that the shim chose, the S3 client and its support for
conditional puts, and the original ENTRYPOINT. It prints one `PAI_RUN_SELFTEST` line per check and exits 0 when all
pass:

```bash
docker run --rm <registry>/physical-ai/isaac-lab:<layered tag> --self-test
```

## When something is missing: degraded mode

`pai-run` never stops a run because of its own problem. It prints a `PAI_RUN_DEGRADED` line and goes on:

| Problem | What happens |
|---|---|
| No usable Python | The shim runs the original ENTRYPOINT; no contract |
| `PAI_RUN_CONTRACT` is not valid | The workload runs without the contract |
| No S3 client, an S3 client without conditional puts, or access to the records denied | The workload runs with the soft deadline and the redaction, without records |
| An internal error before the start | The workload runs as if the layer were not there |
| A failed upload or record write during the run | A `PAI_RUN_WARN` line; log parts are retried at the next interval |

The only deliberate refusals are the ones with exit code 64.

## Security

- `pai-run` never reads a secret and never prints a credential. AWS access comes from the default credential chain:
  the entry's job role on AWS Batch, EKS Pod Identity, or a local profile.
- It writes only below its own run's prefixes, and a run id that another job holds stops the run before anything is
  written or run.
- It calls the AWS CLI with an argument list, never through a shell, and starts Python isolated.
- Both copies of the output are redacted. Settings and prompts still appear in the records and in the job's
  environment, which others on the team can see: never put confidential text into a setting.
