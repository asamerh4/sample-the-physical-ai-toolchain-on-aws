# Command reference

This page lists the `pai edh` commands for everyday work, the conventions that scripts and agents rely on, and the
full command tree. `pai edh <command> --help` explains any command in detail.

In the commands, `<user>` is your EDH user name, `<desktop>` the name of your desktop and `<run id>` the id that a
run prints when it starts.

## Sign in and check your setup

You need four values from the setup: the portal URL, the cluster id, your EDH user name and, while EDH serves its
default self-signed certificate, the certificate's SHA-256 fingerprint, as in the [Quickstart](../README.md#quickstart).

Sign in with your EDH password:

```bash
pai edh login --user <user> --endpoint <portal URL> \
  --cluster-id <cluster id> --tls-pin <sha256>
```

Or sign in with a token. This form asks you to paste a token that you created on the portal page My API Tokens, as
[Onboarding](onboarding.md) explains:

```bash
pai edh login --user <user> --endpoint <portal URL> \
  --cluster-id <cluster id> --tls-pin <sha256> --token-stdin
```

Both remember your user, portal, cluster and pin, so you type them only once. Leave out `--tls-pin` when the portal
has a trusted certificate.

Then check your setup:

```bash
pai edh whoami         # your EDH user, cluster and token expiry
pai edh doctor         # read-only checks, each failing check with its fix
pai edh doctor --aws   # also the AWS side; needs your AWS credentials
pai edh tree           # every command, with what it does
```

`pai edh doctor` exits 0 when no check fails. Its checks are explained in
[Troubleshooting](troubleshooting.md#start-with-pai-edh-doctor).

## Find and run a job

An EDH Catalog job is a ready-made job, such as `gpu-check`. `pai edh run` asks before it submits, and `--yes` skips
the question.

```bash
pai edh catalog                               # what you can run here, where, and what it costs
pai edh run gpu-check --dry-run               # the exact request and its price; sends nothing
pai edh run gpu-check --watch                 # submit, follow to the end, exit 0 on success
pai edh run gpu-check --backend eks --watch   # the same job on your EKS cluster
```

A `gpu-check` run waits about a minute for a GPU and pulls its image in 7.5 to 8.5 minutes. Then it prints a line
such as `GPU NVIDIA L40S, CUDA 12.8`. `--backend eks` needs a connected EKS cluster and the team's EKS settings, as
described in [Jobs on EKS](run-on-eks.md). [Training jobs](training-jobs.md) covers the jobs and their settings.

## Follow a run and get its results

```bash
pai edh runs list                 # your runs, newest first
pai edh runs show <run id>        # state, settings, result, outputs, next step
pai edh runs watch <run id>       # follow a run again
pai edh runs logs <run id>        # its logs; needs your AWS credentials
pai edh runs artifacts <run id>   # its outputs; needs your AWS credentials
pai edh runs cancel <run id>      # stop it; the outputs so far are uploaded
```

`runs show` prints the run record, which is what `pai` saves about a run. Without AWS credentials it has no result
line, because the result is in the run record in Amazon S3. Commands that need your AWS credentials also need EDH's
Region, as the [Quickstart](../README.md#quickstart) explains.

## Use your desktop

```bash
pai edh desktop list                                      # your desktops
pai edh desktop install <desktop>                         # install or update the desktop software
pai edh desktop install <desktop> --smoke --accept-eula   # the same, plus a short self-test
```

`desktop install` runs on your computer with your own AWS credentials and reaches the desktop through AWS Systems
Manager. A re-run with nothing to change takes under 2 minutes. `--accept-eula` accepts NVIDIA's license for the
self-test's process only.

## Add your team's own jobs

`team-catalog` is the folder with your team's own EDH Catalog jobs, and
[Add your own EDH Catalog jobs](catalog-onboarding.md) shows how to write one. Check the team's jobs, then compile
them into the team's lock:

```bash
pai edh catalog validate --overlay team-catalog
pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json
```

The setup commands are in the [one-time setup](one-time-setup.md).

## Commands that have not run live

These commands are in the CLI, but none of them has run live yet. Three of them have a tested alternative, named in
the comment:

```bash
pai edh desktop create <desktop> --install   # create it in the EDH portal instead
pai edh desktop connect <desktop>            # use Connect in the EDH portal
pai edh runs show @last                      # use the run id that the run printed
```

The others have no alternative yet:

```bash
pai edh run isaac-lab-ppo --local --max-iterations 50   # the job image on this computer's GPU
pai edh pipeline run g1-velocity-train-eval --watch     # train, then score in Arena
pai edh runs keep <run id>                              # keep outputs past their 14-day expiry
pai edh batch submit --definition <name>                # a raw AWS Batch job
pai edh batch logs <job id> --follow                    # that job's logs
pai edh share grant <desktop> --to <user>               # share a running desktop
```

## Scripts, agents and exit codes

The output formats and exit codes below come from the code and its offline tests. Of them, only the exit codes of
`--watch` have been observed on live runs.

### Get JSON instead of text

Add `--json` to a command, or set `PAI_EDH_OUTPUT=json` for the whole shell. `pai edh --json <command>` works too.
Two commands differ: `pai edh tree` reads only its own `--json`, and `pai edh container run` takes `--json` only with
`--dry-run`, because a running container writes its own output.

Without JSON, results go to stdout, and messages, warnings and errors go to stderr. `pai edh run <entry> --yes`
prints only the run id on stdout. With JSON, stdout holds exactly one JSON document. With `--watch` or `--follow`, it
holds one JSON line per event, and the last line is the final result.

Each document has this envelope, shown here for a failed desktop start:

```text
{"schema": "pai.edh/v1", "command": "desktop.start", "ok": false,
 "data": {...}, "warnings": ["..."],
 "error": {"code": "edh-error", "exit": 5, "kind": "capacity", "message": "...",
           "edh_status": 500, "edh_request_id": "..."}}
```

`pai edh tree --json` holds only `schema`, `command` and `data`. In the other commands, `ok` is `true` on success,
and `error` is then `null`. On a failure, `error` holds `code`, `exit` and `message`. It can also hold `kind`,
`hint`, `stage`, `step` (pipelines) and `findings` (catalog checks). Errors that EDH returns add `edh_status` and
`edh_request_id`.

Field names are snake_case, times are ISO 8601 in UTC with a `Z`, and money is `{"amount", "currency", "basis"}`.
`pai edh doctor --json` puts every check in `data.checks`, with `key`, `status`, `message` and `remediation`, and the
totals in `data.counts`.

### Answer confirmations in scripts

Some commands ask before they act, and their `--help` lists `--yes`. Without a terminal, or with `--json`, they need
`--yes`. Otherwise they exit 2 and change nothing. If you decline at the prompt, the command exits 1 and changes
nothing.

### General exit codes

Every command uses these codes.

| Code | `error.code` | Meaning |
|---|---|---|
| 0 | `ok` | Success, including no-ops such as starting a desktop that already runs |
| 1 | `aborted` | You declined a confirmation, or interrupted the command |
| 2 | `usage` | Invalid flags, a refusal by the CLI, or a confirmation needed without a terminal |
| 3 | `auth` | Not signed in, an expired, revoked or out-of-scope token, a bad password, or a feature not enabled for you |
| 4 | `not-found` | A desktop, job, stack, queue or definition is not found or not visible to you |
| 5 | `edh-error` | An EDH error, an unexpected answer, or insufficient capacity |
| 6 | `timeout` | A wait limit or a network timeout was reached |
| 7 | `transport` | A DNS, connection or TLS verification failure |
| 8 | `conflict` | The desktop's state forbids the call, a duplicate name, or a limit |
| 9 | `checks-failed` | `pai edh doctor` or `pai edh admin bundle verify` found a failing check, or a catalog check found problems |
| 10 | `run-failed` | A run, job or pipeline step that you followed failed |
| 130 | `interrupted` | Ctrl-C while following a run; nothing is canceled and the run continues |

### Exit codes that differ per command

Some commands give a code a narrower meaning.

`pai edh run`, `runs watch`, `runs logs --follow` and `pipeline run`:

| Code | Meaning |
|---|---|
| 0 | The run, or every pipeline step, succeeded; without `--watch`, it was submitted |
| 4 | The entry or the run is not found, or the entry is not ready here |
| 6 | `--watch-timeout` was reached; the run continues |
| 10 | The run failed; `error.kind` says how |
| 130 | You pressed Ctrl-C: watching stops, nothing is canceled, and the run continues |

`pai edh desktop install`:

| Code | Meaning |
|---|---|
| 0 | Installed, or already up to date |
| 1 | The install was canceled, or you detached with Ctrl-C; a detached install continues on the desktop |
| 2 | Invalid flags, or a refused target: not Ubuntu 24.04 on x86_64, or the account's desktop software serves another EDH cluster |
| 3 | A problem with your EDH token or your AWS identity; the desktop's shared role is refused |
| 4 | Not your desktop, or the PAI Toolchain's desktop software is not deployed |
| 5 | A stage failed; the reason and the end of its log are shown |
| 6 | EDH's own setup is not finished, a step timed out, or the watch limit was reached |
| 7 | Throttling or a network failure |
| 8 | The desktop is stopped, its agent is offline, or another job of the PAI Toolchain runs on it |
| 9 | The verify step failed |

`pai edh doctor`, `pai edh admin bundle verify`, `pai edh catalog validate` and `pai edh catalog compile`:

| Code | Meaning |
|---|---|
| 0 | Nothing failed; warnings do not change the result |
| 2 | Invalid flags, or a setup runbook file (bundle) that cannot be used: missing, another format or another cluster |
| 9 | A check failed: the doctor prints each fix, catalog problems are in `error.findings`, and `compile --check` found the lock out of date |

`pai edh login` and `pai edh admin user` use the general codes, and 3 has one more meaning for each. For
`pai edh login --role operator`, it means that your account is not an EDH administrator. For `pai edh admin user`, it
means that the stored token is not an EDH admin sign-in, or that its user is not an administrator.

### Find out why a run failed

A failed run (exit 10) names its cause in `error.kind`:

| `error.kind` | Meaning |
|---|---|
| `exit-code` | The job's command exited with an error |
| `timeout` | The run reached its time limit: raise `--max-runtime`, with `--allow-long` above the preset's limit |
| `deadline` | An EKS job reached its deadline |
| `oom` | The job ran out of memory, or was killed with exit 137 |
| `image-pull` | AWS Batch could not pull the job's image |
| `unschedulable` | The queue canceled a job that could never be placed, such as one asking for more vCPUs or memory than an instance has |
| `host-terminated` | The instance that the job ran on was terminated |
| `cancelled` | Someone canceled the run |
| `dependency-failed` | A job that it depends on failed |
| `run-id-conflict` | Another job already used this run id; nothing ran |
| `lost` | The job vanished from EDH's listing and left no readable status |

On AWS Batch, a job that only waits for capacity is never canceled. After 10 minutes of waiting, `--watch` prints a
hint, and the job keeps waiting. `watch-timeout` (exit 6) and `interrupted` (exit 130) mean that watching stopped
while the run went on.

### Save a run plan and submit it later

This has not run live yet. A dry run can save its exact request to a file:

```bash
pai edh run gpu-check --dry-run --json --plan-out plan.json
```

Later, submit exactly that request:

```bash
pai edh run --from-plan plan.json --yes
```

`--from-plan` refuses a plan that was changed after `--dry-run` wrote it (exit 2). It exits 8 when the plan was
already submitted, or when its job definition revision is no longer active. `--again` submits a used plan once more,
with a new run id.

## The full command tree

This is the output of `pai edh tree` with the built-in catalog, and the command needs no network access. With a team
catalog, your own `pai edh tree` also lists your team's jobs under `run`. `pai edh tree --options` adds each
command's options, which has not run live yet. Most commands in the tree have not run live yet either. The
[validation record](reference/validation.md) lists those that have.

```text
pai edh
├── admin                        Administrator commands: the one-time setup, TLS pins, EDH users and...
│   ├── bundle                   The one-time setup of edh-on-aws/infra: render it, check the file,...
│   │   ├── render               Write the bundle files from `terraform output` (no AWS or EDH change).
│   │   └── verify BUNDLE_FILE   Check a bundle file, and with --aws whether the AWS steps of the...
│   ├── catalog                  PAI administrator commands for the training-job catalog (AWS...
│   │   └── images [ID]...       Lock the catalog's images and layer the run contract onto them (PAI...
│   ├── stack                    GPU software stacks and the PAI GPU profile (EDH admins, with their...
│   │   ├── create               Create or update a GPU software stack and the PAI GPU profile in one...
│   │   ├── register             Create the software stack (and its VDI profile) for a baked PAI image...
│   │   ├── retire               Deactivate a software stack in EDH and mark it retired in the catalog.
│   │   ├── rollover             Point a software stack at a new AMI (or back at N-1), keeping all its...
│   │   ├── scope                Print the token scope these commands need (no network access).
│   │   └── status               Read-only: PAI software stacks in EDH next to their version catalog.
│   ├── tls-pin                  Print the SHA-256 pin of the EDH portal certificate, for...
│   └── user                     EDH directory accounts for PAI users (EDH administrators only).
│       ├── add NAME             Create EDH users with a random initial password, delivered once...
│       ├── list                 List the EDH directory users (user names only).
│       ├── remove NAME          Offboard a user: revoke their API tokens, delete the account and...
│       └── reset-password NAME  Set a new random password for a user, delivered once (never stored).
├── batch                        Training through the EDH Batch front door.
│   ├── cancel JOB_ID            Cancel (terminate) one of your jobs.
│   ├── definitions              List the job definitions this EDH cluster may submit (latest ACTIVE...
│   ├── list                     List your own jobs, newest first.
│   ├── logs JOB_ID              Print a job's logs (CloudWatch Logs with your AWS credentials), or...
│   ├── queues                   List the job queues this EDH cluster may submit to.
│   ├── show JOB_ID              Show one of your jobs.
│   └── submit                   Submit a job through the EDH Batch front door.
├── catalog                      The PAI job catalog: what you can run here, on which backend, at what...
│   ├── compile                  Compile the catalog sources into the lock that Terraform and the CLI...
│   ├── list                     List the catalog entries with their readiness per backend and the...
│   ├── show ENTRY               Show one entry: settings, presets, inputs, outputs, backends and...
│   └── validate                 Check the catalog sources and overlays (schema, cross-field rules,...
├── container                    PAI images from Amazon ECR on EDH desktops: rootless Podman, GPUs...
│   ├── check                    Check this desktop's container setup: runtime, rootless mode,...
│   ├── list                     List the PAI images on this desktop (the runtime's local store).
│   ├── login                    Sign the container runtime in to this account's ECR registry (valid...
│   ├── policy                   Print the read-only ECR policy that lets EDH's desktop role pull the...
│   ├── pull IMAGE               Pull a PAI image from ECR by the digest its tag names now, and tag it...
│   └── run IMAGE COMMAND        Run a command in a pulled PAI image and exit with the container's...
├── desktop                      GPU desktops: create, connect, schedule, start, stop, resize, delete.
│   ├── connect NAME             Open a running desktop in the native Amazon DCV client (or print the...
│   ├── create [NAME]            Create a GPU desktop.
│   ├── delete NAME              Delete a desktop.
│   ├── install NAME             Install or update the PAI software on your desktop (SSM Run Command).
│   ├── list                     List your desktops.
│   ├── resize NAME              Change the instance type of a stopped desktop (same Availability Zone).
│   ├── schedule NAME PRESET     Show or set a desktop's schedule.
│   ├── show NAME                Show one desktop with its live state.
│   ├── start NAME               Start a stopped desktop.
│   ├── stop NAME                Stop a desktop (the disk and your files stay).
│   └── wait NAME                Wait until a desktop is running (or stopped).
├── doctor                       Check the EDH integration end to end.
├── eks                          GPU jobs on PAI's EKS clusters through EDH (Amazon EKS Containers).
│   ├── cancel NAME              Cancel (delete) one of your EKS jobs and its pods.
│   ├── clusters                 List the EKS clusters EDH shows you, and what your team's settings...
│   ├── images                   List the images of EDH's container catalogue that your team's EKS job...
│   ├── list                     List your own EKS jobs, newest first.
│   ├── logs NAME                Print a job's logs (CloudWatch Logs with your AWS credentials), or...
│   ├── show NAME                Show one of your EKS jobs: state, shape, conditions and hints.
│   └── submit                   Submit a GPU job through EDH to a PAI EKS cluster.
├── env                          The pai CLI and PAI Python environments in EDH's shared /apps, with...
│   ├── status                   Show the synced versions, their platforms and the default, and...
│   └── sync                     Install this checkout's pai CLI and PAI Python environments into the...
├── image                        Desktop images: bake on a temporary EDH desktop, list and show...
│   ├── bake                     Bake a PAI desktop image on a temporary EDH desktop (a dry run unless...
│   ├── list                     PAI images in this account and Region, with their version-catalog slot.
│   └── show AMI_ID              One image: versions, tags, snapshots and catalog slot.
├── init                         Write the team's non-secret EDH settings into config.json once.
├── login                        Sign in to EDH once; every later `pai edh` command uses the stored...
├── logout                       Revoke the stored EDH token and delete it from the token store.
├── pipeline                     Chains of catalog runs: AWS Batch steps through EDH, and steps on...
│   ├── cancel PIPELINE_RUN      Cancel the queued and running Batch steps of a pipeline run (through...
│   ├── list                     List the catalog's pipelines and the pipeline runs recorded on this...
│   ├── resume PIPELINE_RUN      Continue a pipeline run: submit what has not started, and run failed...
│   ├── run ID|FILE              Plan and start a pipeline (a catalog pipeline id or a pipeline file).
│   ├── show ID|FILE             Show a pipeline: its steps, their entries, wiring and parameters...
│   └── status PIPELINE_RUN      Show the steps of a pipeline run, their states, and the failed step's...
├── run                          Run a catalog entry through EDH (AWS Batch or EKS).
│   ├── arena-g1-dex3-eval       Arena G1 Dex3 evaluation of a GR00T checkpoint
│   ├── arena-g1-velocity-eval   Arena G1 velocity evaluation
│   ├── arena-smoke              Arena smoke (zero-action rollout)
│   ├── cosmos3-nano-generate    Cosmos 3 Nano video-to-video generation, 1 GPU
│   ├── gpu-check                GPU check (1 GPU)
│   ├── gpu-check-gr00t          GPU check on the GR00T compute (1 GPU)
│   ├── gr00t-n16-finetune       GR00T N1.6 fine-tune, 1 GPU
│   ├── gr00t-n17-finetune       GR00T N1.7 fine-tune, 1 GPU
│   ├── gr00t-n17-finetune-4gpu  GR00T N1.7 fine-tune, 4 GPUs
│   └── isaac-lab-ppo            Isaac Lab PPO, 1 GPU
├── runs                         Your catalog runs: list, show, watch, logs, artifacts, cancel, rerun...
│   ├── artifacts RUN            List (or download) a run's outputs:...
│   ├── cancel RUN               Cancel one of your runs (only a job in your own EDH listing; EDH...
│   ├── keep RUN                 Copy a run's outputs into the versioned models bucket, so they...
│   ├── list                     List your runs (with --team: the team's), newest first.
│   ├── logs RUN                 Print a run's logs: CloudWatch with your AWS credentials, else the...
│   ├── rerun RUN                Run a recorded run again: the same request, apart from the run id...
│   ├── show RUN                 Show one run: state, settings, inputs, result, outputs (with their...
│   └── watch RUN...             Follow runs to their end; the exit code is the outcome (Ctrl-C stops...
├── share                        Share a running desktop with another EDH user (view or collaborate).
│   ├── grant NAME               Share one of your running desktops with another user.
│   ├── link SHARE_ID            Open a share you received in the browser (needs EDH's link sharing...
│   ├── list NAME                List shares of your desktops and shares you received.
│   ├── profiles                 List the permission profiles a share can use.
│   └── revoke SHARE_ID          End a share of your desktop, or one you received (asks for your EDH...
├── token                        Your EDH API tokens: list, renew, and the scope documents pai uses.
│   ├── list                     List your active EDH API tokens (hints only; the one pai uses is...
│   ├── renew                    Renew the stored token now when that extends it (pai also renews...
│   └── scope                    Print a role's scope document, to paste as the custom scope on the...
├── tree                         Show every pai edh command as a tree, with what it does (local, read...
└── whoami                       Show the EDH user, cluster and token (hint and expiry only) that pai...
```
