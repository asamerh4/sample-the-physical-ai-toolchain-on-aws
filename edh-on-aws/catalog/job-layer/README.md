# The run recorder (`pai-run`)

The run recorder is one small layer in each catalog image whose [EDH Catalog job](../README.md) uses it. With it,
every run of that image leaves a record, keeps its logs, and keeps its outputs when it fails. The code calls it the
run contract. Engineers who only run jobs and read their results follow [Training jobs](../../docs/training-jobs.md).

The image's own entrypoint needs no change, and the recorder never stops a run because of its own failure. It is made
for every way a job starts: the CLI, the EDH portal, a pipeline or a local run. Launches from the EDH portal,
pipelines and local runs are not tested live.

This folder holds four files:

- [`pai_run.py`](pai_run.py), the recorder. It needs Python 3.8 or later and only the standard library.
- [`pai-run.sh`](pai-run.sh), the template of the shim `/usr/local/lib/pai/pai-run`, the new ENTRYPOINT of a layered
  image.
- [`Containerfile`](Containerfile), the template of the Podman and Docker fallback builder.
- [`buildspec.yml`](buildspec.yml), which runs `pai edh admin catalog images --build --write-lock` in AWS CodeBuild.
  It is optional.

## Add the recorder to the images and deploy

Do this with AWS credentials once per image version, after the components' images are in Amazon ECR, because the
command can lock only images that exist. It is part of deploying the catalog, not an EDH-side change: it needs Amazon
ECR rights and no EDH sign-in.

1. Add the layer where a job wants it, and write the image lock. `<entry_ids>` is one or more job ids:

   ```bash
   pai edh admin catalog images <entry_ids> --project-name <project_name> \
     --build --write-lock
   ```

2. Deploy the job definitions:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

Two forms of the command only read, and neither is tested live. To see what ECR holds now:

```bash
pai edh admin catalog images --project-name <project_name>
```

To see the plan, which pushes and writes nothing:

```bash
pai edh admin catalog images --project-name <project_name> --build --dry-run
```

### How the command chooses and tags images

Without ids, the command takes the images of the jobs that are on by default. With ids, it takes those of the named
entries or image keys. For a team's job, also pass the team's lock with `--lock <dir>/catalog.lock.json`, because the
command does not read `PAI_EDH_CATALOG_LOCK`.

`--project-name` fills `{project}` in the repository names. It defaults to `physical-ai` and is not read from your
settings, so pass your Terraform `project_name`. `--repository KEY=REPO` and `--tag KEY=TAG` override single keys,
for example `--repository gr00t-training-n16=physical-ai/groot-training`.

The command takes the catalog's exact `tag`, or the newest pushed tag that matches its `tag_pattern`, never `latest`.
The image must be linux/amd64. The layered tag is `<base tag>-pairun1-<build>-<first 8 hex of the base digest>`. The
base digest gives a rebuilt image its own layered tag, because the PAI Toolchain's image builds push the same base
tags again.

The command never moves a tag and never deletes an image. An existing layered tag of the same base image is reused,
and one of another base image is refused (exit 8).

Entries with contract `none` lock the base image as it is, and so does a base image that already carries
`ai.pai.run-contract=v1`. Without `--build`, an image without a current layer keeps an older layer or its previous
lock. Otherwise it is locked with contract `none`, and a warning names the command to run.

The default builder, `registry`, adds the layer inside Amazon ECR and pulls nothing. `--builder podman` and
`--builder docker` build the rendered `Containerfile` and pull the base image, 16 to 30 GB for the PAI Toolchain's
images. These two builders are not tested live.

The registry builder cannot run the image. So run `pai edh run gpu-check` (and `gpu-check-gr00t`) or the
[self-test](#check-an-image-with-the-self-test) once per image key.

### Permissions

You need read and push rights on the catalog repositories only. No EDH token is used.

- `ecr:GetAuthorizationToken`, for the Podman and Docker builders only.
- `ecr:DescribeRepositories`, `ecr:DescribeImages`, `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`,
  `ecr:BatchCheckLayerAvailability` and `ecr:GetLifecyclePolicy`.
- With `--build`: `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` and `ecr:PutImage`.

### The image lock

The image lock is the list of exact image versions your jobs run. `--write-lock [FILE]` writes it to
`edh-on-aws/infra/catalog-images.auto.tfvars.json`, or to FILE, and Terraform reads it as `catalog_images`. Every
`uri` is pinned by digest. The contract and the features come from the image labels `ai.pai.run-contract` and
`ai.pai.feature.<name>=<value>`, never from the catalog. Keys that were not processed, or that failed this time, keep
their previous values.

Check the lifecycle rules of the repositories before you lock. A count-based lifecycle rule in Amazon ECR can expire
a digest that a job definition pins, and jobs then fail at the image pull. The PAI Toolchain's CDK and workshop
templates keep 5 images, so widen the rule or exclude the catalog's tags.

One locked image looks like this in the file:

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

Never commit this file, because it names your account's registry. Git ignores it, and the command warns when a path
is not ignored. The command also prints every digest change against the previous lock, and warns when:

- a repository has a count-based lifecycle rule;
- the newest tag that matches a pattern changed, so review that image before you apply;
- a job needs a feature or the recorder that its locked image lacks. Terraform then skips that job and says why.

### Lock the images from AWS CodeBuild

[`buildspec.yml`](buildspec.yml) runs the same command in CodeBuild, for example right after an image build. This
path is not tested live.

1. Set `PAI_PROJECT_NAME` to your `project_name`, and `PAI_LAYER_ENTRIES` to the entry ids. By default it takes the
   jobs that are on by default. `PAI_LAYER_BUILDER` is `registry` (default) or `docker`.
2. Give the project's role the permissions above. The Docker builder also needs privileged mode.
3. After the build, copy the image lock, the build artifact, into `edh-on-aws/infra/` of the checkout you apply
   from.

## How a run ends

| Exit code | State in `status.json` | When |
|---|---|---|
| The workload's code | `succeeded` (0) or `failed` | The normal case. Killed by signal N means 128 + N; SIGKILL is reported as kind `oom` |
| 64 | none written | Refused, nothing ran: the run id is invalid or another job's, `PAI_RUN_ID` differs from the Batch job name, or an array child |
| 124 | `timed-out` | The soft deadline was reached; the outputs were copied to `partial/` |
| 143 (130) | `cancelled`, or `timed-out` after the budget | Stopped by the platform with SIGTERM (SIGINT) |
| 126, 127 | `failed` | The workload's command is not executable or does not exist |

The soft deadline (exit 124) is not tested live.

When you follow a run with `--watch` or `pai edh runs watch <run id>`, the CLI exits 10 if the run failed, with an
error kind. On a cancel, the recorder uploads no outputs itself. Whatever the workload uploaded stays in place.

## Make an image ready for the recorder

An image is ready for the recorder when:

- it has `/bin/sh`, and Python 3.8 or later at the image key's `python` path, as `python3` on `PATH`, or as
  `/usr/bin/python3`;
- that Python can import `boto3`, or the AWS CLI is on `PATH`, in a version from August 2024 or later. Older clients
  cannot make the conditional put of the start record, which means degraded mode;
- it is linux/amd64, and its ENTRYPOINT and CMD do not rely on being process 1.

The image's own entrypoint needs no change. It should upload its outputs when its output variables are set, for
example `CHECKPOINT_BUCKET` and `CHECKPOINT_PREFIX`, and skip the upload when they are not. It should name local
folders after `PAI_RUN_ID` when that is set.

An image may also carry the recorder itself:

1. Install the three files of [What a layered image contains](#what-a-layered-image-contains).
2. Set the ENTRYPOINT to `/usr/local/lib/pai/pai-run`, and keep your command in `CMD`.
3. Set the label `ai.pai.run-contract=v1`.

`pai edh admin catalog images` then locks the image as it is. Features that entries can require are image labels
`ai.pai.feature.<name>=<value>`.

### Check an image with the self-test

`pai-run --self-test`, as the only argument, checks the Python that the shim chose, the S3 client and its conditional
puts, and the original ENTRYPOINT. It prints one `PAI_RUN_SELFTEST` line per check and exits 0 when all pass. The
self-test is not tested live.

Sign Docker in to your Amazon ECR registry first. The command pulls the whole image, 16 to 30 GB for the PAI
Toolchain's images:

```bash
docker run --rm <registry>/<project_name>/isaac-lab:<layered tag> --self-test
```

## When something is missing: degraded mode

`pai-run` never stops a run because of its own problem. It prints a `PAI_RUN_DEGRADED` line and goes on:

- With no usable Python, the shim runs the original ENTRYPOINT, without the recorder.
- When `PAI_RUN_CONTRACT` is not valid, the workload runs without the recorder.
- With no S3 client, no conditional puts or no access to the records, the workload runs with the soft deadline and
  the redaction, but without records. `arena-g1-velocity-eval` runs this way, because the Python in its image cannot
  use its boto3 in isolated mode. It still uploads its report.
- After an internal error before the start, the workload runs as if the layer were not there.
- A failed upload or record write during the run prints a `PAI_RUN_WARN` line, and log parts are retried at the next
  interval.

The only deliberate refusals are the ones with exit code 64.

## Security

- `pai-run` never reads a secret and never prints a credential. Its AWS access is the job role on AWS Batch, EKS Pod
  Identity, or a local profile.
- It writes only below its own run's prefixes. A run id that another job holds stops the run before anything runs.
- It calls the AWS CLI with an argument list, never through a shell, and starts Python isolated.
- It redacts both copies of the output: the job's log stream and the uploaded log.
- The Podman and Docker builders get the ECR password only in an owner-only temporary file, removed right after.
- Settings and prompts appear in the records and in the job's environment, which others on the team can see. Never
  put confidential text into a setting.

## Internals

The sections below describe how the recorder works inside. You need them only to change `pai-run` or to debug it.

### What a layered image contains

The layer adds three files and changes the image configuration, nothing else:

- `/usr/local/lib/pai/pai-run`, mode 0755: the shim, with the image key's Python and the base image's ENTRYPOINT
  written in.
- `/usr/local/lib/pai/pai_run.py`, mode 0644: the recorder.
- `/etc/pai/entrypoint.json`, mode 0644: the base image's `Entrypoint`, `Cmd`, `WorkingDir` and `User`.

The new configuration has `ENTRYPOINT ["/usr/local/lib/pai/pai-run"]`, the base image's `CMD` unchanged, and four
labels:

- `ai.pai.run-contract`: `v1`.
- `ai.pai.run-contract.build`: 8 hex characters of the SHA-256 over `pai_run.py`, the shim template and the shim's
  Python path.
- `ai.pai.base-digest`: the base image's digest, `sha256:<64 hex>`.
- `ai.pai.base-tag`: the base image's tag.

### How the shim starts a run

Without `PAI_RUN_CONTRACT`, for example in a plain `docker run`, the shim runs the original ENTRYPOINT with the same
arguments, and the image behaves as before. With `PAI_RUN_CONTRACT`, it starts `pai_run.py`, isolated (`-I`), in the
first Python that works: the image key's `python`, then `python3` on `PATH`, then `/usr/bin/python3`. When no Python
works, it prints `PAI_RUN_DEGRADED no usable python` and runs the original ENTRYPOINT.

Every step that starts a program is an `exec`. So on Amazon EKS and locally, `pai-run` is process 1: it forwards
signals and reaps orphaned processes. On AWS Batch the job definitions turn on `initProcessEnabled` for that.

The workload is the contract's `entrypoint` when the entry sets one, else the original ENTRYPOINT. It gets the
arguments that `pai-run` received: the job definition's `command`, the Kubernetes `args`, or the image's `CMD`.

### What `pai-run` does for every run

1. It settles the run id. That is `PAI_RUN_ID`, which the CLI always sets. Else it is the EKS Job name
   (`PAI_EDH_JOB`), or on AWS Batch portal runs `<entry>-j<12 hex of the Batch job id>`, the same across retries.
   Else it is a new `<entry>-<yymmdd>-<hhmmss>-<4 hex>`.
2. It finds the owner. On AWS Batch, `batch:DescribeJobs` on its own job gives EDH's owner tag `edh:JobOwner`
   (verified). If that call is denied, the claimed owner is marked not verified. On EKS the owner is `PAI_EDH_OWNER`,
   from the Job's EDH owner label, and locally the operating-system user. The owner is display data and never decides
   access.
3. It renders the entry's output variables, for example `CHECKPOINT_PREFIX: "{outputs.prefix}"`, where
   `{outputs.prefix}` is `<base>/<run id>`. Local runs have no outputs bucket, so their outputs stay in the mounted
   folders.
4. It writes the start record `runs/<entry>/<run id>/run.json` with a conditional put (`If-None-Match: *`). An
   existing record is accepted only for the same AWS Batch job or EKS Job, which is a retry. Otherwise it prints
   `PAI_RUN_CONFLICT run id <id> is already used by another job; nothing ran` and exits 64.
5. It prints the first log line,
   `PAI_RUN <run id> entry=<entry> outputs=s3://<bucket>/<prefix>/ records=<records location>`. Portal users find
   their run from this line.
6. It sends every line of the workload's output to the job's log stream and to a log copy. Both are redacted: tokens
   of EDH, Hugging Face and GitHub, AWS access key ids, authorization and EDH token headers, bearer tokens, PEM
   blocks, and the values of secret-like keys.

### What `pai-run` does while a run goes on, and at its end

7. Logs: the copy is uploaded as append-only parts `logs/<entry>/<run id>/part-<attempt>-<00001>.log`. A part goes
   up every `log_sync_seconds` (by default 300 s on AWS Batch, 60 s on EKS and locally), at 8 MiB, and at the end.
   Above 2 GiB per run, one rotating part keeps the newest 8 MiB.
8. Heartbeat: at the start, every 60 s and at the end, `heartbeat.json` records the time, the progress, the last line
   and the attempt.
9. Periodic sync: with `outputs.sync_interval`, changed files of `collect_on_failure` are copied to
   `<prefix>/partial/` on that interval.
10. Soft deadline: the budget T is `PAI_EDH_TIMEOUT_SECONDS`, which the CLI always sets. On AWS Batch it is at most
    the attempt timeout, and it is never above the entry's cap. A portal run uses the attempt timeout, or the portal
    preset's runtime when EDH sends 86400 seconds for an empty Execution timeout. At T minus the grace, `pai-run`
    stops the workload (SIGTERM, then SIGKILL), copies `collect_on_failure` to `<prefix>/partial/` and exits 124.
    The grace is `upload_grace_seconds`, else 10% of T within 2 to 10 minutes, and at most half of T. On EKS, T counts
    from the first pod's start, because the Job deadline covers every pod. A CLI run on EKS also ends no later than
    the submit time plus T plus the start-up allowance.
11. Platform signal, such as a cancel, the hard timeout or pod deletion: it forwards SIGTERM (or SIGINT), waits 20 s,
    flushes the logs, writes the status `cancelled` and exits 143 (130). AWS Batch sends SIGKILL about 30 s after
    SIGTERM, so a cancel has no time for large uploads.
12. End: after a non-zero exit, it copies `collect_on_failure` to `<prefix>/partial/`. Then it writes the final log
    part, the output manifest (at most 1000 keys, none after a cancel), the metrics, the one-line result,
    `status.json` and the index record. It exits with the workload's exit code.

`collect_on_failure` paths are absolute: `/tmp/checkpoints/run/model_9.pt` lands at
`<prefix>/partial/tmp/checkpoints/run/model_9.pt`. Symbolic links are never followed, and the newest files go first.

### The records

The records location comes from the contract: `s3://<records-bucket>/v1` for cloud runs, or `file://<folder>` for
local runs, where the records are in `<run folder>/record/v1/`. Below `v1/` the layout is the same everywhere:

- `runs/<entry>/<run id>/run.json`, written once with a conditional put: `pai.edh.run/v1`, with the entry, redacted
  settings, backend, owner, source, outputs and `created_at`.
- `runs/<entry>/<run id>/status.json`, written at the start and at the end: `pai.edh.run-status/v1`, with the state,
  exit code, kind, reason, timings, budget, outputs, metrics and result.
- `runs/<entry>/<run id>/heartbeat.json`, written at the start, every 60 s and at the end:
  `pai.edh.run-heartbeat/v1`, with the time, attempt, progress and last line.
- `logs/<entry>/<run id>/part-<attempt>-<00001>.log`, append-only: the redacted output.
- `index/<yyyy-mm>/<entry>/<run id>.json`, written at the start and at the end: `pai.edh.run-index/v1`, with the
  state, owner, source, times, result and outputs URI.

The entry's job role may write only its own prefixes: `runs/<entry>/*`, `logs/<entry>/*` and `index/*/<entry>/*` in
the records bucket, and `edh-runs/<entry>/*` in the outputs bucket.

### The variables

- `PAI_RUN_CONTRACT`, set by the job definition (AWS Batch), the admission policy (EKS) or the CLI (local): the
  contract, as compact JSON.
- `PAI_RUN_ID`, set by the CLI: the run id. It is absent for portal runs.
- `PAI_RUN_META`, set by the CLI: at most 1024 bytes of JSON about the submit, with the CLI version, git state,
  preset, pipeline, user and time.
- `PAI_EDH_TIMEOUT_SECONDS`, set by the CLI always, and optionally by a portal user: the run's maximum runtime in
  seconds.
- `PAI_EDH_PROFILE`, `PAI_CATALOG` and `PAI_BACKEND`, set by the job definition or the admission policy: the entry id,
  `v1/<entry version>/<12 hex of the entry digest>`, and `batch`, `eks` or `local`.
- `PAI_EDH_JOB`, `PAI_EDH_OWNER` and `PAI_EDH_JOB_UID`, set by the EKS admission policy: the Job name, its EDH owner,
  and the Job's UID.

`pai-run` sets `PAI_RUN_ID`, the output variables, `PYTHONUNBUFFERED` and `PAI_RUN_ACTIVE` for the workload.
`PAI_RUN_ACTIVE` keeps a nested `pai-run` from wrapping the workload twice. Users cannot set `AWS_BATCH_*` names.

### `PAI_RUN_CONTRACT`

Terraform renders the contract into each job definition from the catalog lock. The EKS admission policy injects the
same document, and the CLI builds it for local runs. A document that is not valid JSON, or whose `v` is not 1, means
degraded mode. Unknown fields are ignored.

An example, for `isaac-lab-ppo`:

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
 "log_sync_seconds": null,
 "sync_interval_seconds": null,
 "upload_grace_seconds": null,
 "max_runtime_s": 28800,
 "default_runtime_s": 1800,
 "startup_s": 900}
```

Its fields:

- `records`: `s3://<bucket>/v1`, `file://<absolute folder>`, or null for no records.
- `outputs`: where outputs go (`s3://<bucket>/<base>/<run id>/`), the output variables, and the local folder the
  workload writes to.
- `collect_on_failure`: absolute paths copied to `partial/` after a non-zero exit and at the soft deadline.
- `observe`: the progress pattern, and the metrics from a file or a log pattern, with a one-line `result` template.
- `record_env`: variables whose values go into the record's `settings`, redacted.
- `entrypoint`: replaces the image ENTRYPOINT on every backend. Null keeps the original.
- `log_sync_seconds`, `sync_interval_seconds` and `upload_grace_seconds`: overrides of the timing defaults. Null
  keeps them.
- `max_runtime_s`, `default_runtime_s` and `startup_s`: the entry's cap, the portal preset's runtime, and the
  start-up allowance on EKS.
