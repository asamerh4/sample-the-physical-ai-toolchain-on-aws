# Training jobs

EDH Catalog jobs are the PAI Toolchain's ready-made GPU jobs for Isaac Lab training, GR00T fine-tuning, Isaac Lab
Arena evaluation and Cosmos video generation. You start them with `pai edh run`. EDH submits them on your behalf to
one of two backends, AWS Batch or your Amazon EKS cluster, so your EDH sign-in is enough. EDH records you as the owner
of every job and shows you only your own jobs.

Each job has presets for its size: `smoke` is a short test, `full` the real run. Every run gets a run id when it
starts, and the `pai edh runs` commands use it to show the run's state, logs and outputs. A first job takes about 10
minutes and costs less than $1 at list prices.

<img src="images/architecture-training-jobs.png" alt="Diagram of training jobs. EDH's controller role submits jobs to the PAI Toolchain's AWS Batch queues and to the edh-jobs namespace on Amazon EKS, which admission policies guard. Jobs run on the PAI Toolchain's GPU compute and write to Amazon S3. The PAI Toolchain's box also holds the job catalog, Parameter Store, ECR and CloudWatch." width="1200"/>

EDH's controller submits each job to the PAI Toolchain's AWS Batch queues or to the `edh-jobs` namespace on Amazon
EKS, and the job writes its outputs to Amazon S3.

Prerequisites:

- the pai CLI, signed in to EDH as in the [Quickstart](../README.md#quickstart);
- the [one-time setup](one-time-setup.md), done for your EDH cluster;
- AWS credentials only for logs, outputs and a few admin tasks, as described in
  [What works with which identity](#what-works-with-which-identity).

## Run your first job

These steps run `gpu-check`, which checks the whole path and prints the GPU it got. For any other EDH Catalog job,
follow its [tutorial](tutorials/README.md).

1. See what you can run. The list shows every EDH Catalog job that is on, with its state on each backend, the
   expected cost of a default run and its maturity:

   ```bash
   pai edh catalog
   ```

   The row of `gpu-check` reads `ready` under BATCH.

2. See the plan before you submit. The dry run submits nothing. It shows the job, where it runs, the image, the time
   limit, the price per hour, and the expected and maximum cost, followed by the exact request that pai would send
   to EDH.

   ```bash
   pai edh run gpu-check --dry-run
   ```

3. Run the job and follow it to the end. pai asks before it submits, then prints the run id and one line per state.
   `--yes` skips the question.

   ```bash
   pai edh run gpu-check --watch
   ```

   Expect about a minute of waiting for a GPU and 7.5 to 8.5 minutes for the image pull. The check itself runs for
   seconds, and the command exits 0. With AWS credentials, it also prints the result, `GPU NVIDIA L40S, CUDA 12.8`.

4. Read the run record, which is what pai saves about the run: the owner (you), the state, the settings, and the
   outputs with their expiry date and a cost estimate. Use the run id that step 3 printed.

   ```bash
   pai edh runs show <run id>
   ```

   The job also appears on the AWS Batch page of the EDH portal.

   <!-- screenshot: 04-portal-batch-jobs.png -->

   *Screenshot to come: the EDH portal's AWS Batch jobs list, with your Succeeded jobs and you as their owner.*

## What you can run

`pai edh catalog` shows each EDH Catalog job's state on each backend:

- `ready`: you can run it.
- `not deployed`: the setup has not deployed it. `pai edh catalog show <entry>` says why, where `<entry>` is the
  job's id, such as `gpu-check`.
- `not-visible`: it is deployed, but EDH does not show it to you.

The other states are explained in [troubleshooting](troubleshooting.md#training-job-problems).

Six EDH Catalog jobs are on by default:

- `gpu-check` checks the whole path and prints the GPU it got, on AWS Batch or EKS.
- `gpu-check-gr00t` runs the same check on the GR00T compute.
- `isaac-lab-ppo` trains a policy with Isaac Lab reinforcement learning. By default, a G1 humanoid learns to walk.
- `arena-smoke` runs one Isaac Lab Arena episode with cameras, which proves that rendering works.
- `arena-g1-velocity-eval` scores a G1 walking policy in Isaac Lab Arena. It writes no run record yet.
- `gr00t-n17-finetune` fine-tunes NVIDIA GR00T N1.7 on your robot demonstrations. Only its smoke preset has run
  live.

The [tutorials](tutorials/README.md) walk through them: [First GPU job](tutorials/first-gpu-job.md) for both GPU
checks, [G1 walking](tutorials/train-g1-walking.md) and [UR10 reach](tutorials/train-ur10-reach.md) for
`isaac-lab-ppo`, [Score a G1 in Arena](tutorials/score-g1-in-arena.md) for the two Arena jobs, and
[UR3 arm with GR00T](example-ur3-arm.md) for the GR00T fine-tune.

Four more are off by default and run only after you [deploy them](#deploy-an-entry):

- `gr00t-n17-finetune-4gpu` runs the same fine-tune on one 4-GPU instance.
- `gr00t-n16-finetune` fine-tunes GR00T N1.6.
- `arena-g1-dex3-eval` scores a GR00T G1 Dex3 checkpoint in Arena. It needs an image change first.
- `cosmos3-nano-generate` generates a video clip with Cosmos 3 Nano, on EKS or locally, as described in
  [Generate videos with Cosmos](run-on-eks.md#generate-videos-with-cosmos).

The first three of these have [not run live](reference/validation.md#not-run-yet). The catalog also chains jobs into
two [pipelines](#chain-jobs-into-a-pipeline), and your team can [add its own jobs](catalog-onboarding.md).

## Follow a run and get its results

Every `pai edh runs` command takes the run id that `pai edh run` printed. Following, showing and canceling a run need
only your EDH sign-in. Logs, outputs and the result line of `runs show` need your AWS credentials.

List your runs of the last 7 days, or only the runs of one EDH Catalog job:

```bash
pai edh runs list
pai edh runs list --entry <entry>
```

Follow a run to its end, or show its state, settings and outputs:

```bash
pai edh runs watch <run id>
pai edh runs show <run id>
```

Read the end of the log, list the outputs, or download some of them:

```bash
pai edh runs logs <run id> --tail 50
pai edh runs artifacts <run id>
pai edh runs artifacts <run id> --include '*.json' --download <folder>
```

Cancel a run:

```bash
pai edh runs cancel <run id>
```

`--watch` and `runs watch` exit 0 when the run succeeded and 10 when it failed. Ctrl-C stops only the watching, with
exit 130, and the run continues. The other exit codes are in
[Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).

Every run writes its outputs to `s3://<outputs bucket>/edh-runs/<entry>/<run id>/`, and a failed or canceled run
uploads what it wrote so far. Outputs are deleted after 14 days, so download what you need with
`pai edh runs artifacts <run id> --download <folder>`, or [keep them longer](#keep-outputs-longer).

## Change the job

Flags on `pai edh run <entry>` change a run, and a setting flag wins over the preset. `pai edh run <entry> --help`
lists the job's settings with their ranges and defaults, and its presets.

- `--preset full` runs the real run instead of the short test.
- `--task Isaac-Reach-UR10-v0` picks another Isaac Lab task.
- `--max-iterations 1000` sets more or fewer training iterations.
- `--dataset s3://<datasets bucket>/groot-data/<prefix>/` trains GR00T on your own dataset.
- `--embodiment ur3` picks the GR00T settings that match your robot.
- `--checkpoint <run id>` scores an earlier training run.
- `--backend eks` runs the job on your EKS cluster.
- `--yes` submits without asking first.
- `--max-runtime 2h --allow-long` sets a longer time limit.
- `--name <run id>` sets your own run id, and `--label "<text>"` adds a label.
- `--set KEY=VALUE` sets any setting by its catalog key.
- `--after <run id>` starts the job after another run, on AWS Batch only.

The last four have not run live yet. For example, this trains the UR10 reach task with the full preset for 1000
iterations:

```bash
pai edh run isaac-lab-ppo \
  --task Isaac-Reach-UR10-v0 \
  --preset full \
  --max-iterations 1000
```

Before it submits, `pai edh run` shows the price per hour, the expected cost and the maximum cost. The expected cost
is (expected run time + start-up allowance) × price per hour. The maximum is attempts × (time limit + start-up
allowance) × price per hour. Prices are On-Demand list prices, before discounts, storage and data transfer.

Never put a secret in a setting, a label or a prompt: their values are visible in the job description and in EDH's
logs, and pai refuses values that look like secrets. A job that needs a secret, such as a Hugging Face token, reads it
from AWS Secrets Manager at run time.

## What works with which identity

EDH submits your jobs for you, so jobs need only your EDH sign-in. With it alone, you can see the catalog with prices,
run and watch jobs, list, show and cancel your runs, and list EKS clusters. These commands work without AWS
credentials: `pai edh whoami`, `doctor`, `catalog`, `run` with and without `--dry-run`, `runs list`, `runs show`,
`eks clusters`, `desktop list` and `batch queues`.

Your own AWS credentials add reading logs, listing and downloading outputs, each run's result line, and
`pai edh doctor --aws`. They are also needed for `pai edh desktop install`, `pai edh init --refresh`, image builds
and deploying EDH Catalog jobs.

On an EDH desktop without your own AWS identity, you can do what your EDH sign-in allows. Logs and outputs work too if
the setup gave the desktop's shared role read access to runs.

## Start a job from the EDH portal

You can also start an EDH Catalog job from the AWS Batch page of the EDH portal. This path has not run live yet. The
command prints the values to type into the portal's form:

```bash
pai edh catalog show <entry> --portal
```

Portal runs get run records too, and `pai edh runs list --source portal` lists them with their run ids. For EKS jobs,
see [Start an EKS job from the EDH portal](run-on-eks.md#start-an-eks-job-from-the-edh-portal).

## Run on your desktop's GPU

`--local` runs the same image, command and settings on the GPU of the computer you are on, usually your EDH desktop.
No cloud job starts, and the outputs stay in `~/pai-runs/<run id>/`. pai uses Podman, or Docker when Podman is
missing. This path has not run live yet.

1. See the container command first. The dry run prints the exact command and starts nothing:

   ```bash
   pai edh run isaac-lab-ppo --local --dry-run
   ```

2. Start the run:

   ```bash
   pai edh run isaac-lab-ppo --local --max-iterations 50
   ```

A job that reads data from Amazon S3 needs AWS credentials, for example `--aws-profile <profile>`. A job without a
local backend, such as `arena-g1-velocity-eval`, stops with exit 4. The container setup is in
[Containers on EDH desktops](../containers/README.md).

## Chain jobs into a pipeline

A pipeline runs EDH Catalog jobs in order and passes each step's outputs to the next step. The pipeline
`g1-velocity-train-eval` trains a G1 walking policy with `isaac-lab-ppo` (preset `full`), then scores it with
`arena-g1-velocity-eval`. Pipelines have not run live yet.

1. Check the pipeline. The dry run checks the whole pipeline and shows one plan with the expected and the maximum
   cost:

   ```bash
   pai edh pipeline run g1-velocity-train-eval --dry-run
   ```

2. Run it. When every step runs on AWS Batch, pai submits all steps at once, so nothing needs to keep running on your
   computer:

   ```bash
   pai edh pipeline run g1-velocity-train-eval --watch
   ```

`pai edh pipeline status`, `resume` and `cancel` take the pipeline run id. Pipelines cannot use EKS steps yet. The
second pipeline, `gr00t-n17-g1-train-eval`, needs `arena-g1-dex3-eval`, which is off by default.

## Keep outputs longer

`pai edh runs keep` copies a run's outputs into the versioned models bucket, where they are not deleted. It needs your
own AWS credentials with write access to that bucket, and the team setting `edh.runs.modelsBucket`, which
`pai edh init --refresh` writes. The command has not run live yet.

```bash
pai edh runs keep <run id>
```

By default it copies the job's main results, such as the trained policy, and its metrics file. `--all` copies
everything, intermediate checkpoints included.

## Deploy an entry

A job that is off by default, one that `pai edh catalog` shows as `not deployed`, or your team's
[own job](catalog-onboarding.md) runs once it is deployed in `edh-on-aws/infra`. This needs AWS credentials, but no
EDH change and no new setup step.

1. If the job is off by default, turn it on. Edit `edh-on-aws/infra/terraform.tfvars` and add it to
   `catalog_enabled`. The list replaces the default set, so name every job you want to keep, such as the six default
   ones:

   ```hcl
   catalog_enabled = [
     "gpu-check", "gpu-check-gr00t", "isaac-lab-ppo",
     "arena-smoke", "arena-g1-velocity-eval", "gr00t-n17-finetune",
     "<entry>",
   ]
   ```

2. Build the job's image into Amazon ECR, with the guide of its component. Then prepare and lock it, so that your
   jobs run this exact image version. `--build` adds the run recorder, the small layer that saves each run's record,
   logs and outputs:

   ```bash
   pai edh admin catalog images <entry> \
     --project-name physical-ai \
     --build --write-lock
   ```

   Name one or more jobs; the lock keeps the images it already holds. `--project-name` defaults to `physical-ai` and
   is not read from your settings, so change it if your `project_name` differs. The command writes the lock file
   `edh-on-aws/infra/catalog-images.auto.tfvars.json`, which Git ignores. Never commit it.

3. If the job needs values that only you can supply, such as a dataset or a model archive, set them in the same file.
   Secrets go into `catalog_secrets`, which maps a secret's name to its ARN in AWS Secrets Manager:

   ```hcl
   catalog_adoption_values = {
     gr00t_n17_dataset = "s3://<datasets bucket>/<prefix>/"
   }
   catalog_secrets = {
     hf-token = "<secret ARN>"
   }
   ```

   Adoption values land in job definitions that every EDH user of the cluster can read, so never put a secret there.

4. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

   `pai edh catalog` now shows the job as `ready`.

To offer the job on EKS too, apply `edh-on-aws/eks` again with the catalog's profiles, as in
[Connect EDH to the cluster](run-on-eks.md#2-connect-edh-to-the-cluster). The job format is in the
[job catalog](../catalog/README.md), and the run recorder in the [run contract](../catalog/job-layer/README.md).

## If something goes wrong

If `pai edh catalog` shows `not deployed`, read the reason with `pai edh catalog show <entry>`, then
[deploy the job](#deploy-an-entry).

A run that waits in `RUNNABLE` for a long time is waiting for capacity: AWS has no free GPU of that type yet, or other
jobs fill the compute environment. Let it wait. A wait for capacity is never canceled, and one job waited 26 minutes
for a `g6e.4xlarge`. After 10 minutes, the watch prints a hint.

A run that is canceled after about 10 minutes in `RUNNABLE` asks for more vCPUs, memory or GPUs than the instance type
has. Fit the job's resources to the instance type, then apply again.

If `pai edh runs show` prints no result line, add your AWS credentials, because the result comes from the run record.
`arena-g1-velocity-eval` writes no record yet.

A Franka task fails with a missing file, because the catalog image's Isaac Lab 3.0.0-beta2 looks for the Franka model
where NVIDIA no longer serves it. Use another task.

More problems and fixes are in [troubleshooting](troubleshooting.md#training-job-problems).
