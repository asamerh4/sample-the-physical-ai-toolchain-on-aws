# Train and evaluate on AWS with your EDH sign-in

Status (2026-12-21): partly tested live ([validation status](../README.md#validation-status)). Runs on AWS Batch
are tested live. The EDH portal, local runs and pipelines are not tested live.

## What you get

You run ready-made GPU jobs on AWS Batch with only your EDH sign-in. Your first job takes about 10 minutes and costs
less than $1 at list prices.

## Words on this page

- **EDH** (Engineering Development Hub) is the portal in your AWS account that gives you GPU desktops and runs your
  jobs. EDH records you as the owner of every job and shows you only your own jobs.
- The **job catalog** holds the ready-made jobs. An **entry** is one job. A **preset** is its size: `smoke` is a
  short test, `full` is the real run.
- A **backend** is the service that runs a job: AWS Batch, or your own Amazon EKS cluster.
- A **run id** is the name of one run. pai prints it when the run starts.

## Before you start

- You can sign in: [README Start here](../README.md#start-here).
- Training through EDH is set up on your cluster. When you work alone, you did that in
  [Turn on training through EDH](one-time-setup.md#turn-on-training-through-edh).
- AWS credentials are optional. [What works with which identity](#what-works-with-which-identity) lists the few
  tasks that need them.

## Your first job

These four steps run the GPU check. For any other entry, follow its
[step-by-step tutorial](tutorials/README.md).

1. See what you can run here.

   ```bash
   pai edh catalog    # tested live
   ```

   It lists the entries that are on, with their state on each backend, the expected cost of a default run and
   their maturity. The row of `gpu-check` reads `ready` under BATCH.

2. Preview the job. A dry run shows the plan and submits nothing.

   ```bash
   pai edh run gpu-check --dry-run    # tested live
   ```

   The plan names the entry, where it runs, the image, the time limit, the price per hour, and the expected and
   maximum cost. It ends with the exact request that pai would send to EDH.

3. Run the job and follow it to the end.

   ```bash
   pai edh run gpu-check --watch    # tested live
   ```

   pai asks before it submits; `--yes` skips the question. It prints the run id, then one line per state.

   In the live test, the job waited about 1 minute for a GPU, pulled its image in 7.5 to 8.5 minutes and ran for
   seconds. The command exited 0. With AWS credentials, pai also prints the result: `GPU NVIDIA L40S, CUDA 12.8`.

4. Read the run record: what pai saves about the run.

   ```bash
   pai edh runs show <run id>    # tested live
   ```

   Use the run id that step 3 printed. You see the owner (you), the state, the settings, the outputs with their
   expiry date and a cost estimate.

The job also appears on the AWS Batch page of the EDH portal.

<!-- screenshot: 04-portal-batch-jobs.png -->
> **Screenshot to come:** The EDH portal's AWS Batch jobs list, with your Succeeded jobs and you as their owner.

## What you can run

`pai edh catalog` shows the state of each entry on each backend:

- `ready`: you can run it.
- `not deployed`: the setup has not deployed it. `pai edh catalog show <entry>` says why.
- `not-visible`: it is deployed, but EDH does not show it to you.

The other states are explained in [Fix a problem](troubleshooting.md#training-job-problems). These are the built-in
entries:

| Entry | What it does | Tested live | Tutorial |
|---|---|---|---|
| `gpu-check` | Checks the whole path and prints the GPU it got | Yes, on Batch and EKS | [First GPU job](tutorials/first-gpu-job.md) |
| `gpu-check-gr00t` | The same check on the GR00T compute | Yes | [First GPU job](tutorials/first-gpu-job.md) |
| `isaac-lab-ppo` | Trains a policy with Isaac Lab reinforcement learning; by default a G1 humanoid learns to walk | Yes: smoke, full and UR10 reach | [G1 walking](tutorials/train-g1-walking.md), [UR10 reach](tutorials/train-ur10-reach.md) |
| `arena-smoke` | Runs one Isaac Lab Arena episode with cameras, which proves that rendering works | Yes | [Score a G1 in Arena](tutorials/score-g1-in-arena.md) |
| `arena-g1-velocity-eval` | Scores a G1 walking policy in Isaac Lab Arena | Yes; it writes no run record yet | [Score a G1 in Arena](tutorials/score-g1-in-arena.md) |
| `gr00t-n17-finetune` | Fine-tunes NVIDIA GR00T N1.7 on your robot demonstrations | Smoke run only | [UR3 arm with GR00T](example-ur3-arm.md) |
| `gr00t-n17-finetune-4gpu` | The same fine-tune on one 4-GPU instance; off by default | No | None |
| `gr00t-n16-finetune` | Fine-tunes GR00T N1.6; off by default | No | None |
| `arena-g1-dex3-eval` | Scores a GR00T G1 Dex3 checkpoint in Arena; off by default, needs an image change | No | None |
| `cosmos3-nano-generate` | Generates a video clip with Cosmos 3 Nano, on EKS or locally | [See its status](run-on-eks.md#cosmos-video-generation) | None |

An entry that is off by default runs only after you deploy it ([Deploy an entry](#deploy-an-entry)). The catalog
also chains entries into two pipelines
([Chain jobs into a pipeline](#chain-jobs-into-a-pipeline-not-tested-live)). To add your own entry, see
[Bring your own job into the catalog](catalog-onboarding.md).

## Follow a run and get its results

| You want to | Command | Needs AWS credentials |
|---|---|---|
| List your runs of the last 7 days | `pai edh runs list` | No |
| Follow a run to its end | `pai edh runs watch <run id>` | No |
| See state, settings and outputs | `pai edh runs show <run id>` | No, except for the result line |
| Read the end of the log | `pai edh runs logs <run id> --tail 50` | Yes |
| List the outputs | `pai edh runs artifacts <run id>` | Yes |
| Download some outputs | `pai edh runs artifacts <run id> --include '*.json' --download <folder>` | Yes |
| Cancel a run | `pai edh runs cancel <run id>` | No |

Every command in this table was tested live on 2026-12-21, with explicit run ids. Add `--entry <entry>` to
`pai edh runs list` to see the runs of one entry only.

`--watch` and `runs watch` exit 0 when the run succeeded and 10 when it failed. Ctrl-C (exit 130) stops only the
watching; the run continues. The other exit codes are in
[Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).

Every run writes its outputs to `s3://<outputs bucket>/edh-runs/<entry>/<run id>/`. A failed or canceled run
uploads what it wrote so far.

> **Warning:** Outputs are deleted after 14 days. Download what you need with
> `pai edh runs artifacts <run id> --download <folder>`, or keep them
> ([Keep outputs longer](#keep-outputs-longer-not-tested-live)).

## Change the job

Add flags to `pai edh run <entry>`. A setting flag wins over the preset.

| You want | Add | Tested live |
|---|---|---|
| The real run instead of the short test | `--preset full` | Yes |
| Another Isaac Lab task | `--task Isaac-Reach-UR10-v0` | Yes |
| More or fewer training iterations | `--max-iterations 1000` | Yes |
| Your own dataset for GR00T | `--dataset s3://<datasets bucket>/groot-data/<prefix>/` | Yes |
| GR00T settings that match your robot | `--embodiment ur3` | Yes |
| To score an earlier training run | `--checkpoint <run id>` | Yes |
| To run on your EKS cluster | `--backend eks` | Yes |
| No question before the submit | `--yes` | Yes |
| A longer time limit | `--max-runtime 2h --allow-long` | No |
| Your own run id, or a label | `--name <run id>`, `--label "<text>"` | No |
| Any setting by its catalog key | `--set KEY=VALUE` | No |
| To start after another run (Batch only) | `--after <run id>` | No |

`pai edh run <entry> --help` lists the entry's settings with their ranges and defaults, and its presets.

Before it submits, `pai edh run` shows the price per hour, the expected cost and the maximum cost. The expected
cost is (expected run time + start-up allowance) × price per hour. The maximum is attempts × (time limit + start-up
allowance) × price per hour.

Prices are On-Demand list prices, before discounts, storage and data transfer.

> **Warning:** Never put a secret in a setting, a label or a prompt. Their values are visible in the job
> description and in EDH's logs, and pai refuses values that look like secrets. An entry that needs a secret, such
> as a Hugging Face token, reads it from AWS Secrets Manager at run time.

## What works with which identity

EDH submits your jobs for you, so jobs need only your EDH sign-in.

| What you have | What you can do |
|---|---|
| Only your EDH sign-in | See the catalog with prices, run and watch jobs, list, show and cancel your runs, list EKS clusters |
| Also your own AWS credentials | Also read logs, list and download outputs, see each run's result line, and run `pai edh doctor --aws` |
| An EDH desktop, without your own AWS identity | The first row. Logs and outputs too, if the setup gave the desktop's shared role read access to runs |

These ran live without AWS credentials on 2026-12-21: `pai edh whoami`, `doctor`, `catalog`, `run` (with and
without `--dry-run`), `runs list`, `runs show`, `eks clusters`, `desktop list` and `batch queues`.

These also need AWS credentials: `pai edh desktop install`, `pai edh init --refresh`, image builds and deploying
entries.

## Start a job from the EDH portal (not tested live)

To start an entry from the AWS Batch page of the EDH portal, print the values to type into its form:

```bash
pai edh catalog show <entry> --portal    # not tested live
```

Portal runs get run records too, and `pai edh runs list --source portal` lists them with their run ids. For EKS
jobs, see [Start an EKS job from the EDH portal](run-on-eks.md#start-an-eks-job-from-the-edh-portal-not-tested-live).

## Run on your desktop's GPU (not tested live)

`--local` runs the same image, command and settings on the GPU of the computer you are on, usually your EDH
desktop. It uses Podman, or Docker when Podman is missing. No cloud job starts, and the outputs stay in
`~/pai-runs/<run id>/`.

```bash
pai edh run isaac-lab-ppo --local --dry-run    # not tested live
pai edh run isaac-lab-ppo --local --max-iterations 50    # not tested live
```

The dry run prints the exact container command and starts nothing. An entry that reads data from Amazon S3 needs
AWS credentials, for example `--aws-profile <name>`. An entry without a local backend, such as
`arena-g1-velocity-eval`, stops with exit 4.

The container setup is in [Containers on EDH desktops](../containers/README.md).

## Chain jobs into a pipeline (not tested live)

A pipeline runs entries in order and passes each step's outputs to the next step. The pipeline
`g1-velocity-train-eval` trains a G1 walking policy with `isaac-lab-ppo` (preset `full`), then scores it with
`arena-g1-velocity-eval`.

```bash
pai edh pipeline run g1-velocity-train-eval --dry-run    # not tested live
pai edh pipeline run g1-velocity-train-eval --watch    # not tested live
```

The dry run checks the whole pipeline and shows one plan with the expected and the maximum cost. When every step
runs on AWS Batch, pai submits all steps at once, so nothing needs to keep running on your computer.

`pai edh pipeline status`, `resume` and `cancel` take the pipeline run id. Pipelines cannot use EKS steps yet. The
second pipeline, `gr00t-n17-g1-train-eval`, needs `arena-g1-dex3-eval`, which is off by default.

## Keep outputs longer (not tested live)

`pai edh runs keep` copies a run's outputs into the versioned models bucket, where they are not deleted.

```bash
pai edh runs keep <run id>    # not tested live
```

By default it copies the entry's main results, such as the trained policy, and its metrics file. `--all` copies
everything, intermediate checkpoints included. It needs your own AWS credentials with write access to the models
bucket, and the team setting `edh.runs.modelsBucket`, which `pai edh init --refresh` writes.

## If something goes wrong

| You see | Do this |
|---|---|
| `not deployed` in `pai edh catalog` | Read the reason in `pai edh catalog show <entry>`, then follow [Deploy an entry](#deploy-an-entry) |
| A run waits in `RUNNABLE` for a long time | AWS has no free GPU of that type yet, or other jobs fill the compute environment. Wait: after 10 minutes the watch prints a hint |
| A run is canceled after about 10 minutes in `RUNNABLE` | It asks for more vCPUs, memory or GPUs than the instance type has. Fit the entry's resources to it, then apply again |
| No result line in `pai edh runs show` | The result comes from the run record, which needs your AWS credentials. `arena-g1-velocity-eval` writes no record yet |
| A Franka task fails with a missing file | The catalog image's Isaac Lab 3.0.0-beta2 looks for the Franka model where NVIDIA no longer serves it. Use another task |

A wait for capacity is never canceled. In the live test, one job waited 26 minutes for a `g6e.4xlarge`. For more
problems and fixes, see [Fix a problem](troubleshooting.md#training-job-problems).

## Deploy an entry

You deploy entries in `edh-on-aws/infra`, with AWS credentials. Do it when `pai edh catalog` shows
`not deployed` for an entry you need, or after you add your own entry
([Bring your own job into the catalog](catalog-onboarding.md)).

1. Turn on an entry that is off by default: add it to `catalog_enabled` in `edh-on-aws/infra/terraform.tfvars`.
   This list replaces the default set, so name every entry you want to keep.

2. First build the entry's image into Amazon ECR, with the guide of its component. Then lock the images, so your
   jobs run these exact image versions.

   ```bash
   pai edh admin catalog images <entry_ids> --project-name <project_name> --build --write-lock    # tested live
   ```

   `--build` adds the run recorder, a small layer that saves each run's record, logs and outputs. `--project-name`
   is the `project_name` of your PAI deployment: it defaults to `physical-ai` and is not read from your settings.

   The command writes the lock file `edh-on-aws/infra/catalog-images.auto.tfvars.json`. Git ignores it: never
   commit it.

3. If the entry needs values that only you can supply, set them in the same variable file.
   `catalog_adoption_values` holds them, for example a dataset or a model archive.

   `catalog_secrets` maps a secret's name, such as `hf-token`, to its ARN. Adoption values land in job definitions
   that every EDH user of the cluster can read, so never put a secret there.

4. Apply.

   ```bash
   terraform -chdir=edh-on-aws/infra apply    # tested live
   ```

   Then `pai edh catalog` shows the entry as `ready`. No EDH change and no new setup step are needed.

To offer the entry on EKS too, apply `edh-on-aws/eks` again with the catalog's profiles
([Connect your EKS cluster](run-on-eks.md#connect-your-eks-cluster-once)). The entry format is in
[catalog/README.md](../catalog/README.md), and the run recorder in
[catalog/job-layer/README.md](../catalog/job-layer/README.md).

## Next

- [Step-by-step tutorials for every catalog entry](tutorials/README.md)
- [Run jobs on your Amazon EKS cluster](run-on-eks.md)
- [Bring your own job into the catalog](catalog-onboarding.md)
