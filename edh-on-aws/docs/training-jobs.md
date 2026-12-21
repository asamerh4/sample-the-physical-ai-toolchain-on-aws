# Run PAI training through EDH

This is the developer guide for engineers who run PAI training and evaluation jobs through EDH: from a laptop or an
EDH desktop, with your EDH sign-in, on PAI's AWS Batch compute (the Batch front door) or on a PAI EKS cluster (the
EKS front door), or on your own desktop's GPU (`--local`). Every job is an entry of the PAI **job catalog**
([`edh-on-aws/catalog/`](../catalog/)): a reviewed recipe with typed settings, presets, a time limit and its outputs.
EDH records you as the owner of every job and shows you only your own jobs.

Before this guide: an account and `pai edh login` ([onboarding.md](onboarding.md)), and a team whose PAI
administrator deployed the front door ([one-time setup](one-time-setup.md#batch-front-door-and-the-job-catalog)).

## Your first job in three commands

```bash
pai edh catalog                      # what you can run here, where, and what a smoke run costs
pai edh run gpu-check --watch        # a 1-GPU job through EDH; exit 0 when it succeeded
pai edh runs show @last              # the run: state, settings, outputs, logs
```

`pai edh run <entry>` without a preset uses the entry's default preset, usually a short smoke run. It prints the
plan (entry, backend, preset, settings, time limit, price per hour and the expected and maximum cost) and asks before
it submits; `--yes` skips the question, `--dry-run` prints the exact EDH request and submits nothing.

## What can I run here?

`pai edh catalog` lists every entry with its state on each backend:

| State | Meaning |
|---|---|
| `ready` | Deployed and visible to you: `pai edh run` submits it |
| `ready (drift)` | Deployed from another catalog version than your checkout: it runs; `--require-current` refuses it |
| `ready (legacy)` | Deployed without the run contract: it runs, but without run records, status or failure outputs |
| `not-deployed` | The PAI administrator has not deployed it; the reason and the fix are shown |
| `not-visible` | Deployed, but EDH does not show it to you (visibility tag, allow-list) |
| `disabled` | The queue or definition is switched off |
| `not-allowed` | A feature flag or your token's scope stops it (`pai edh login` refreshes the scope) |
| `unreachable` | EDH could not list the backend; try later |

`pai edh catalog show <entry>` shows the settings, presets, inputs and outputs, and `--portal` the values for the
EDH portal's form. The built-in entries:

| Entry | What it does | GPUs | Backends | On by default |
|---|---|---|---|---|
| `gpu-check` | Proves the whole path in about ten minutes (token, visibility, submit policy, compute, image pull, GPU) | 1 | Batch, EKS, local | yes |
| `gpu-check-gr00t` | The GPU check on the GR00T compute environment | 1 | Batch, local | yes |
| `isaac-lab-ppo` | Trains a locomotion policy with Isaac Lab reinforcement learning (rsl_rl PPO) in headless Isaac Sim | 1 | Batch, EKS, local | yes |
| `arena-g1-velocity-eval` | Scores an Isaac Lab G1 velocity policy in Isaac Lab Arena and uploads the report | 1 | Batch, EKS | yes |
| `arena-smoke` | One zero-action Arena episode with cameras: proves Isaac Sim rendering on the compute | 1 | Batch, EKS, local | yes |
| `gr00t-n17-finetune` | Fine-tunes NVIDIA GR00T N1.7 on a LeRobot v2 dataset, offline from staged model archives | 1 | Batch, EKS, local | yes |
| `gr00t-n17-finetune-4gpu` | The N1.7 fine-tune on one 4-GPU instance | 4 | Batch, EKS | no (experimental) |
| `gr00t-n16-finetune` | Fine-tunes GR00T N1.6 on a UR3 dataset | 1 | Batch, EKS, local | no (experimental) |
| `arena-g1-dex3-eval` | Scores a GR00T N1.7 g1_dex3 checkpoint in the Arena G1 blue-box task | 1 | Batch, EKS, local | no (needs an image change) |
| `cosmos3-nano-generate` | Cosmos 3 Nano video-to-video generation of one clip | 1 | EKS, local | no (needs an image change) |

Entries that are off by default are deployed only when the PAI administrator lists them in `catalog_enabled`; a
team can add its own entries with an overlay ([`catalog/README.md`](../catalog/README.md)).

## Examples per entry

```bash
# GPU check: the first job on a new cluster, on Batch, EKS or this desktop
pai edh run gpu-check --watch
pai edh run gpu-check --backend eks --watch
pai edh run gpu-check-gr00t --watch                 # accounts with GR00T but without Isaac Lab

# Isaac Lab PPO: smoke (10 iterations, 256 environments), then a full run
pai edh run isaac-lab-ppo --watch
pai edh run isaac-lab-ppo --preset full --max-iterations 3000 --num-envs 4096 --watch
pai edh run isaac-lab-ppo --task Isaac-Velocity-Rough-G1-v0 --framework skrl

# Arena: score the checkpoint of a PPO run (a run id, or @last:<entry>)
pai edh run arena-g1-velocity-eval --checkpoint @last:isaac-lab-ppo --watch
pai edh run arena-smoke --watch

# GR00T N1.7: smoke (15 steps), then a full fine-tune on your dataset
pai edh run gr00t-n17-finetune --watch
pai edh run gr00t-n17-finetune --preset full --dataset s3://<datasets bucket>/<prefix>/ --max-steps 5000
pai edh run gr00t-n17-finetune-4gpu --preset full --tune-visual true          # when deployed

# GR00T N1.6 and the Dex3 evaluation (when deployed)
pai edh run gr00t-n16-finetune --dataset s3://<datasets bucket>/<prefix>/
pai edh run arena-g1-dex3-eval --checkpoint @last:gr00t-n17-finetune

# Cosmos 3 Nano on the EKS front door (when deployed)
pai edh run cosmos3-nano-generate --prompt "a robot picks a red cube" --input-clip s3://<bucket>/<clip>.mp4
```

`pai edh run <entry> --help` lists the entry's own settings with their ranges and defaults, and its presets. Settings
are typed flags (`--max-iterations 3000`); `--set KEY=VALUE` sets any setting or input by its catalog key (for
scripts). Inputs take an S3 URI or the run id of an earlier run whose outputs have the right kind
(`--checkpoint <run id>`); a producer that has not finished yet becomes a job dependency (Batch).

## Running an entry

| You want | Use |
|---|---|
| Starting values | `--preset smoke` or `--preset full`; setting flags win over the preset |
| Another time limit | `--max-runtime 2h` (outputs are uploaded before the limit); above the preset's limit only with `--allow-long`, never above the entry's limit |
| Another backend | `--backend batch`, `--backend eks` (`--cluster <name>` when several clusters offer the entry), `--local` |
| Your own run id or a label | `--name my-ppo-1`, `--label "lr sweep 3"` (never confidential: labels are visible to the team) |
| Start after another run | `--after <run id>` (Batch only) |
| Only the request | `--dry-run --json --plan-out plan.json`, then `pai edh run --from-plan plan.json --yes` |

The price comes from the AWS Price List API with your AWS credentials, else from EDH's pricing endpoint with your
token: expected cost = (expected run time + start-up) × hourly price; the cap = attempts × (time limit + start-up) ×
hourly price. Prices are On-Demand list prices before discounts.

Never pass secrets in settings: the values are visible in EDH's job description and logs, and the CLI refuses values
that look like secrets. Entries that need a secret (a Hugging Face token, for example) read it from AWS Secrets
Manager through their job role.

## Following a run

```bash
pai edh runs list                     # your runs, newest first (EDH's listing plus this computer's records)
pai edh runs watch <run id>           # follow it; Ctrl-C stops watching, never the run
pai edh runs logs <run id> --follow   # the job's log (CloudWatch with your AWS credentials, else the run records)
pai edh runs show <run id>            # state, settings, inputs, outputs, timings, exit code
pai edh runs cancel <run id>          # cancel a queued or running job of yours
```

`RUN` may be a run id, `@last` or `@last:<entry>`. With `--watch` the exit code is the run's outcome:

| Exit | Meaning |
|---|---|
| 0 | The run succeeded |
| 10 | The run failed (`error.kind` says how: the workload's exit code, a time limit, a lost job, a dependency) |
| 130 | You pressed Ctrl-C; nothing was cancelled and the run continues |
| 2, 3, 4, 6, 7, 8 | Usage, sign-in or scope, not found or not ready, a wait limit, network, conflict (as in the [user guide](user-guide.md#8-scripts-and-agents)) |

## Results

Every run writes its outputs to `s3://<outputs bucket>/edh-runs/<entry>/<run id>/` (deleted after 14 days unless
kept), and its record, status and log parts to the team's run-records bucket. `pai edh runs artifacts <run id>`
lists the outputs and their kinds (`rl-checkpoint`, `gr00t-checkpoint`, `eval-report`, `arena-results`, `video`);
`pai edh runs keep <run id>` copies the artifacts with a kind, plus the metrics, to the models bucket
(`edh.runs.modelsBucket`), where they are not deleted. On a desktop without your own AWS identity, the team's
run-records read grant (bundle step `OP-I4`) lets `runs` read the records.

## Iterating fast

```bash
pai edh runs rerun @last --set max_iterations=200          # the same run with one change, a new run id
pai edh run isaac-lab-ppo --local --max-iterations 50 --mount-source
pai edh run isaac-lab-ppo --local --dry-run                # the exact container command, starts nothing
pai edh runs rerun @last --local --set max_iterations=200
```

`--local` runs the entry on this machine's GPU with rootless Podman (Docker as a fallback): the same image digest,
command and environment as the deployed Batch definition, with the outputs in `~/pai-runs/<run id>/`
(`edh.runs.localDir`, or `--out DIR`) instead of S3.

- From the deployment it takes the image digest and the deploy-time constants (Region, archives); without an EDH
  sign-in, or for an entry that is not deployed, it uses the catalog's image tag in ECR with your AWS credentials,
  and runs only entries whose constants need nothing but the Region.
- The container gets the settings, constants and inputs by name, never on a command line. It never gets the EDH
  token, AWS credentials (unless `--aws-profile NAME`, which mounts `~/.aws` read-only, or `--pass-env AWS_NAME`,
  which passes one `AWS_*` variable by name), `--privileged`, ports or the host network.
- An entry that reads S3 (an S3 input, staged archives) needs `--aws-profile NAME`; on an EDH desktop with rootless
  Podman the desktop's role is used when it may read the data.
- `--dataset ./dir` mounts a folder read-only where the entry reads it; the run id of an earlier local run feeds the
  next local run. `--mount-source` bind-mounts the checkout's entrypoint and code over the image's (read-only).
- Before anything starts it checks the container runtime, the CDI GPU devices (`pai edh container check`), the GPU
  memory the entry needs and free disk. Results are in `<run dir>/outputs/<n>/` and the log in
  `<run dir>/logs/container.log`; `pai edh runs show|logs|artifacts <run id>` work as for cloud runs; Ctrl-C stops the
  container (exit 130).
- No extra cloud cost; a desktop on workday hold keeps running while it is busy.
- Entries without a local backend exit 4 (for example `arena-g1-velocity-eval`, whose script uploads its report even
  outside AWS Batch until its image carries that change).

## Chains and pipelines

A pipeline chains catalog entries. `pai edh pipeline list` and `show <id>` show the catalog's pipelines
(`g1-velocity-train-eval`, `gr00t-n17-g1-train-eval`) and your pipeline runs on this machine; a pipeline file (YAML or
JSON, `kind: Pipeline`) works the same way.

```bash
pai edh pipeline run g1-velocity-train-eval --set iterations=500 --watch
pai edh pipeline status @last
pai edh pipeline resume @last --watch
pai edh pipeline cancel @last
```

- Before anything is sent, the CLI checks the whole pipeline (entries, presets, no cycles, input kinds, the entry
  rules, readiness), pre-assigns every step's run id and shows one plan with the expected cost and the cap;
  `--dry-run` prints the exact EDH forms and writes nothing.
- When every step runs on AWS Batch, all steps are submitted at once with EDH's job dependencies, and nothing needs
  to keep running on your machine; when a step fails, AWS Batch fails its dependants.
- With a step on this machine (`backend: local`) the CLI starts each step when its parents have succeeded; without
  `--watch` it starts what it can and exits, and `resume` continues. EKS steps are not supported in pipelines yet
  (exit 4).
- `resume` starts the steps that have not started and runs failed ones again with new run ids; it first looks every
  run id up in EDH's listing, so nothing is submitted twice. `cancel` cancels the queued and running steps through EDH
  and the steps not started yet.
- Exit codes: 0 when every step succeeded, 10 with the failed step and its kind, 130 on Ctrl-C (nothing is
  cancelled). Not used: EDH Workflows, HPC job chains, background processes.

## The EDH portal

**Batch.** In EDH's **AWS Batch** page, pick a `pai-<env>-<entry>` job definition and a PAI queue; the definition
carries the entry's portal preset, and `pai edh catalog show <entry> --portal` prints the values to type. Portal runs
get the same run records as CLI runs.

**EKS.** In EDH's **Amazon EKS Containers** page:

1. Pick the image as the profile's tag (`pai edh catalog show <entry> --portal` prints it).
2. Namespace: `edh-jobs`.
3. Job name: 1 to 51 characters, lowercase letters, digits and `-`, no dots.
4. GPUs: the profile's exact count (the portal's default of 0 is refused).
5. Leave CPUs and memory at 1 and 1 to get the profile's shape; an explicit memory must be at least the profile's.
6. Set `PAI_EDH_PROFILE=<profile>` in the tab labelled "Override Entry Point" when one image serves several profiles.
7. No command or argument override unless the profile allows it.
8. Only the profile's settings, plus `PAI_EDH_TIMEOUT_SECONDS` of at least 60. Values are never secrets: EDH logs them.
9. Outputs land at `s3://<outputs bucket>/edh-runs/<profile>/<job name>/`.
10. Your jobs: `https://<portal>/containers/eks/list?namespace=edh-jobs` (bookmark it). Delete with
    `pai edh eks cancel <name>` or EDH's own delete view. A refusal always states what to change.

## The EKS front door from the CLI

`pai edh run <entry> --backend eks` is the everyday way. For raw EKS jobs:

```bash
pai edh eks clusters                         # the clusters EDH shows you, and what your team's front doors offer
pai edh eks submit --entry gpu-check         # a job from a profile (--image picks the profile by its image)
pai edh eks submit --entry gpu-check --dry-run   # the exact form, nothing sent
pai edh eks list                             # your EKS jobs, newest first
pai edh eks show <name>
pai edh eks logs <name> --follow             # CloudWatch when the front door ships logs; else kubectl or runs logs
pai edh eks cancel <name>
pai edh eks images                           # the images of your team's profiles (--all: every visible one)
```

The offer comes from the team settings `edh.eks`, which `pai edh init --refresh` writes from each front door's
metadata. The rules: namespace `edh-jobs` (never `default`, `kube-*` or `osmo*`), Kubernetes 1.36 or later, the
profile's image, GPU count and limits, job names of at most 51 lowercase characters, user names that are valid
Kubernetes label values, and no secrets in the environment. `pai edh doctor` checks `eks.namespace`,
`eks.user-label`, `eks.access`, `eks.clusters`, `eks.version` and `eks.reach`; with `--aws` also the cluster's
version and endpoint (`eks.cluster:<name>`) and EDH's access entry (`eks.access-entry:<name>`).

## Scripting and agents

- `--json` on every command (or `PAI_EDH_OUTPUT=json`) prints one `pai.edh/v1` envelope; with `--watch`, one JSON
  line per state change and the envelope last.
- `--dry-run --json --plan-out plan.json` saves the exact request; `pai edh run --from-plan plan.json --yes` submits
  exactly that and refuses a plan that was edited (a different run id or definition, unreadable values, a value that
  looks like a secret); `--again` submits a used plan once more with a new run id.
- The exit codes above are stable; `error.kind` names the failure.

## What works with which identity

| You have | Works |
|---|---|
| Only your EDH sign-in (token) | `catalog`, `run` on Batch and EKS, `runs list`, `show`, `watch`, `cancel` and `rerun`, `pipeline` with Batch steps, `eks` commands, prices from EDH |
| Also your own AWS identity | `runs logs` from CloudWatch, `runs artifacts` and `keep`, prices from the AWS Price List API, `--local` with S3 inputs (`--aws-profile`), `doctor --aws` |
| An EDH desktop without your own AWS identity | Everything of the first row; `runs` reads the records through the desktop role when the team attached the read grant (`OP-I4`); `--local` with data the desktop role may read |

## Troubleshooting

| You see | Do this |
|---|---|
| `not-deployed` in `pai edh catalog` | The reason says what is missing (an image lock, a component, an adoption value); ask the PAI administrator, who runs `pai edh admin catalog images --build --write-lock` and applies `edh-on-aws/infra` |
| `not-visible` | The definition is deployed but EDH does not show it to you: the visibility tag or the Batch allow-list (`OP-C5`) |
| `not-allowed`, or a scope warning in `pai edh doctor` | `pai edh login` once more: it creates a token with the current scope |
| Exit 10 with `kind` `timeout` | The run hit its time limit: `--max-runtime` (with `--allow-long` above the preset) |
| A Batch job stays `RUNNABLE` and then fails after about 10 minutes | The front door's queue cancels jobs that cannot be placed: the compute environment has no capacity or quota for the instance type |
| `ready (drift)` | The deployed entry comes from another catalog version: pull the team's catalog, or ask for a new apply |
| An EKS job is refused | The message names the rule (namespace, GPUs, image, environment name); `pai edh eks submit --dry-run` shows the form |
| Something else | `pai edh doctor` (`catalog.*`, `batch.*`, `eks.*`), then send its `--json` output (it contains no secrets) to your PAI administrator |

## Deploy an entry

For the PAI administrator: compile and check the lock (`pai edh catalog compile --check` in CI; `pai edh catalog validate`
for an overlay), lock its images (`pai edh admin catalog images --build --write-lock`), set adoption values and
`catalog_enabled` in `edh-on-aws/infra`, apply it, and for EKS feed `terraform output -raw catalog_eks_profiles` into
`edh-on-aws/eks`. The run contract for image authors (variables, exit codes 64, 124 and 143, the labels
`ai.pai.run-contract` and `ai.pai.feature.*`, `--self-test`, the degraded mode) is in
[`catalog/job-layer/README.md`](../catalog/job-layer/README.md); authoring entries and overlays, in
[`catalog/README.md`](../catalog/README.md). A team overlay from the first YAML file to the first run is in
[`catalog-onboarding.md`](catalog-onboarding.md).
