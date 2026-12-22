# EDH integration for the Physical AI Toolchain (Preview)

Preview. [Validation status](#validation-status) lists what ran on a live cluster (2026-12-17 to 2026-12-21).

Train robot policies on AWS GPUs with only your sign-in to
[EDH (Engineering Development Hub)](https://github.com/awslabs/engineering-development-hub), and work on a private
GPU desktop with Isaac Sim. EDH is an open-source portal in your own AWS account that gives you GPU desktops and runs
your jobs. This optional component connects EDH to the Physical AI Toolchain (PAI): the training, simulation and
data components of this repository.

## What you get

- A private GPU desktop with Isaac Sim 6.2 and Isaac Lab 3.0, installed with one command from your computer.
- Training and evaluation jobs on AWS Batch, or on your Amazon EKS cluster, that you start with only your EDH sign-in.
- Run records, logs and outputs that you read back with `pai edh runs`.
- No change to EDH's code: a one-time setup connects PAI to EDH.

## Is this for you?

It fits when:

- You run EDH 26.11.x (tested with 26.11.0) in the AWS account and Region where you use PAI.
- Someone with admin rights on EDH and on the account does a one-time setup. One person can do all of it.
- Your computer runs Linux or macOS with git and Python 3.10 or later.

Otherwise:

- No EDH yet: install it first with [EDH's own installer](https://github.com/awslabs/engineering-development-hub).
- No EDH, and one GPU workstation is enough: use the toolchain's [Isaac Sim component](../isaac-sim-on-aws/).

## Start here

Pick your route:

- **Nobody has connected PAI to your EDH cluster yet.** This is the usual case, and you can do it alone. Follow
  [Set up PAI on your EDH cluster](docs/one-time-setup.md); it includes your first job and your desktop.
- **The setup is done**, by a teammate or by you on another computer. Take the ten minutes below, then
  [get a GPU desktop](docs/gpu-desktop.md) and [pick a tutorial](docs/tutorials/README.md).

### Your first 10 minutes

Everything runs on your own computer. You need these values
([where to find them](docs/onboarding.md#before-you-start)):

- your EDH user name and password;
- the portal URL and the cluster id;
- while EDH uses its self-signed certificate: the certificate pin, the certificate's fingerprint.

Does your computer also have AWS credentials? Then set EDH's Region before you sign in, as
[What works with only your EDH sign-in](#what-works-with-only-your-edh-sign-in) explains.

1. Get the code and install the `pai` CLI. On Ubuntu, install git and Python's venv first:
   `sudo apt-get update && sudo apt-get install git python3-venv`.

   ```bash
   # tested live
   GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://github.com/aws-samples/sample-the-physical-ai-toolchain-on-aws.git
   cd sample-the-physical-ai-toolchain-on-aws
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e .
   ```

   `GIT_LFS_SKIP_SMUDGE=1` skips large sample files that you do not need yet. In the live test, the install took
   31 seconds. In a new terminal, run `source .venv/bin/activate` in this folder again.

2. Sign in. New account? First change the initial password in the portal: My Account > Change my password.

   ```bash
   pai edh login --user <you> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>   # tested live
   ```

   It asks for your EDH password and prints `Logged in to <cluster id> as <you> (user role).` pai keeps the token
   and remembers the rest, so next time `pai edh login` is enough.

   Leave out `--tls-pin` when the portal has a trusted certificate. With single sign-on,
   [sign in with a token](docs/onboarding.md#sign-in-with-a-token-instead-of-a-password) instead (`--token-stdin`).

3. Check your sign-in and your setup.

   ```bash
   # tested live
   pai edh whoami
   pai config set edh.project <project>   # only if your EDH desktop project is not pai
   pai edh doctor
   ```

   `whoami` prints your user, cluster, portal and token expiry. `doctor` only reads. It prints a fix for each
   failing check, ends with a `Summary:` line, and exits 0 when no check fails.

   On a new computer, `doctor` may warn that "your settings name no EKS front door yet". Jobs then run on AWS
   Batch, and [Get the team's EKS settings](docs/run-on-eks.md#get-the-teams-eks-settings) adds EKS.

4. See what you can run.

   ```bash
   # tested live
   pai edh tree
   pai edh catalog
   ```

   `tree` lists every command with what it does. `catalog` lists the ready-made jobs, called catalog entries: where
   each one can run and what a short test of it costs. `gpu-check` shows `ready` in the BATCH column.

5. Run your first job: a GPU check on AWS Batch.

   ```bash
   # tested live
   pai edh run gpu-check --dry-run
   pai edh run gpu-check --yes --watch
   ```

   The dry run shows the plan and its price, and submits nothing. `--yes` skips the question before the real run.

   The real run prints its run id, the run's name, then each state: waiting for capacity, pulling the image,
   running. In the live test, it waited about 1 minute for a GPU, pulled its image in 7.5 to 8.5 minutes and cost
   under $1. It exits 0 when the job succeeds.

6. Read the run record: what pai saved about the run.

   ```bash
   # tested live
   pai edh runs list
   pai edh runs show <run id>
   ```

   Use the run id that step 5 printed. `runs show` prints the state, you as the owner, and a cost estimate.

   The result line, "GPU NVIDIA L40S, CUDA 12.8" in the live test, needs your own AWS credentials. Without them,
   `runs show` warns that it cannot read the run records, which is expected.

The EDH portal lists your job under AWS Batch Containers > My Batch Jobs, with you as its owner.

<!-- screenshot: 04-portal-batch-jobs.png -->
> **Screenshot to come:** The EDH portal's AWS Batch jobs list, with your gpu-check job marked Succeeded.

The [newcomer test](tests/newcomer/README.md) checks this path on a fresh Ubuntu 24.04 computer:

- It runs steps 1 to 4 and the dry run of step 5, without AWS credentials and with a token sign-in.
- The whole run took about 5 minutes, including creating and removing that computer.
- The real job and step 6 ran live separately.

### What works with only your EDH sign-in

Jobs need only your EDH sign-in, because EDH submits them for you. Some tasks also need your own AWS credentials:

| Only your EDH sign-in (tested live) | Also your own AWS credentials |
|---|---|
| `pai edh whoami`, `doctor`, `catalog`, `run` (with or without `--dry-run`), `runs list`, `runs show`, `desktop list`, `batch queues`, `eks clusters` | `pai edh desktop install`, `runs logs`, `runs artifacts`, `runs keep`, `doctor --aws`, and the setup: Terraform, image builds, `pai edh admin catalog images` |

With AWS credentials, set EDH's Region before you sign in, for example with `export AWS_DEFAULT_REGION=<region>`
(not tested live). Keep that line in your shell profile too, because pai reads the Region on every command.
Otherwise pai uses `us-east-2`, the Region in the committed `config.json`, also for the secret that keeps your token.

## What it costs

- A GPU desktop costs its hourly price while it runs. Stop it when you finish; a stopped desktop still pays for its
  disk.
- Desktops that `pai edh desktop create` makes default to a workday hold (not tested live). EDH keeps them running
  08:00 to 19:00 UTC on weekdays, about 231 hours a month (an estimate).
- `pai edh run` shows the hourly price, the expected cost and the maximum before it submits. In the live test, the
  GPU check cost under $1. Full trainings cost about $0.85 for a UR10 arm and about $2.41 for a G1 humanoid.
- EDH refuses new desktops once the desktop budget is used up.
- Run outputs expire after 14 days unless you keep them with `pai edh runs keep` (not tested live).

These job prices are On-Demand list prices of one `g6e.4xlarge` (one NVIDIA L40S), before discounts, storage and
data transfer.

## Validation status

The live tests ran in one test account with an EDH 26.11.0 cluster and PAI inside EDH's network.

| What you want to do | Status | Date |
|---|---|---|
| Connect PAI to your EDH cluster ([one-time setup](docs/one-time-setup.md)) | Partly tested live. Not tested live: the runbook's portal and account steps, a first `pai edh init`, `pai edh admin bundle render`, `bundle verify --aws` | 2026-12-18 to 2026-12-21 |
| Sign in and check the setup (`pai edh login`, `doctor`, `doctor --aws`) | Tested live; 29 checks of `doctor --aws` passed | 2026-12-17 to 2026-12-21 |
| Start on a fresh computer with only an EDH sign-in ([newcomer test](tests/newcomer/README.md)) | Tested live: every step except the real job (its `--live` option, not tested live) | 2026-12-21 |
| Add or remove teammates (`pai edh admin user ...`) | Not tested live | — |
| Install Isaac Sim and Isaac Lab on a desktop made in the EDH portal | Tested live on a G7 desktop: every stage, the verify step and the smoke test. Not tested live: add-ons, `--cancel`, `--logs` | 2026-12-21 |
| Train with Isaac Lab on the desktop | Tested live in the Newton viewer (`--visualizer newton_gl`). Failed live: the Kit viewer (CUDA error 719). Not tested live: playing back a cloud-trained policy | 2026-12-21 |
| Create, open, schedule or share desktops from the CLI; bake desktop images | Not tested live | — |
| Run the GPU check on AWS Batch | Tested live | 2026-12-21 |
| Train Isaac Lab policies on AWS Batch (G1 walking, UR10 reach) | Tested live, short and full runs. Failed live: `Isaac-Lift-Cube-Franka-v0` in the catalog image | 2026-12-21 |
| Fine-tune GR00T N1.7 on UR3 arm demonstrations | Partly tested live: the 15-step smoke run. Not tested live: the full fine-tune | 2026-12-21 |
| Score a G1 walking policy in Isaac Lab Arena | Tested live (`arena-smoke`, `arena-g1-velocity-eval`). Known limit: the evaluation writes no run record yet | 2026-12-21 |
| Follow runs and get results (`runs list`, `show`, `watch`, `logs`, `artifacts`, `cancel`) | Tested live with run ids, on AWS Batch and EKS. Not tested live: `@last`, `runs keep`, `runs rerun` | 2026-12-22 |
| Add your team's own catalog entry | Tested live, with a UR10 reach entry | 2026-12-21 |
| Run a job on your Amazon EKS cluster | Tested live: `gpu-check` (2026-12-21) and `cosmos3-nano-generate` (2026-12-22) on Kubernetes 1.37 | 2026-12-22 |
| Generate a robot video with Cosmos 3 Nano | <!-- cosmos-status --> Tested live once on EKS: 189 frames at 1280x720 in 11 min on an L40S, about $3.47 | 2026-12-22 |
| Pipelines, `--local` runs, portal launches, the 4-GPU entry, offline model archives, refusing outsiders | Not tested live | — |
| Offline checks | 2325 unit tests pass (35 skipped on macOS); every recorded `terraform test` run passes | 2026-12-21 |

The [live-test record](docs/reference/validation.md) has the evidence for each row, what failed and why, and a
checklist for your own deployment.

## What it does not do yet

- Run pipeline steps on EKS, or send the logs of EKS jobs to CloudWatch. The run records keep those logs.
- A `tools` add-on with extra desktop tools, and mirrors for the PyPI, GitHub and apt downloads of the desktop install.
- Shared desktop pools backed by capacity reservations.
- EDH clusters shared with teams who do not trust each other.

<!-- cosmos-status -->
- Cosmos 3 on AWS Batch, and Cosmos 3 Super (8 GPUs) through EDH. Cosmos 3 Nano runs on EKS
  ([tutorial](docs/tutorials/generate-a-video-with-cosmos.md)).

OSMO is not connected to EDH; it stays a separate component.

## Guides and reference

| I want to | Page | Type |
|---|---|---|
| Connect PAI to my EDH cluster, once | [Set up PAI on your EDH cluster](docs/one-time-setup.md) | Start |
| Sign in, or add a teammate | [Sign in, and add or remove teammates](docs/onboarding.md) | Start |
| Pick a tutorial for a ready-made job | [Choose a tutorial](docs/tutorials/README.md) | Tutorial |
| Run my first GPU job | [Run your first GPU job through EDH](docs/tutorials/first-gpu-job.md) | Tutorial |
| Teach a G1 humanoid to walk | [Train a G1 humanoid robot to walk](docs/tutorials/train-g1-walking.md) | Tutorial |
| Score a G1 walking policy | [Score your G1 walking policy in Isaac Lab Arena](docs/tutorials/score-g1-in-arena.md) | Tutorial |
| Teach a UR10 arm to reach | [Train a UR10 robot arm to reach targets](docs/tutorials/train-ur10-reach.md) | Tutorial |
| Train on my desktop and watch the robots | [Train robot arms on your GPU desktop and watch them learn](docs/tutorials/desktop-train-and-watch.md) | Tutorial |
| Fine-tune GR00T on UR3 arm demonstrations | [UR3 arm with GR00T](docs/example-ur3-arm.md) | Tutorial |
| Get a GPU desktop with Isaac Sim and Isaac Lab | [Get a GPU desktop with Isaac Sim and Isaac Lab](docs/gpu-desktop.md) | Guide |
| Train and evaluate on AWS | [Train and evaluate on AWS with your EDH sign-in](docs/training-jobs.md) | Guide |
| Add my team's own job to the catalog | [Bring your own job](docs/catalog-onboarding.md) | Guide |
| Run jobs on my Amazon EKS cluster | [Run jobs on your Amazon EKS cluster](docs/run-on-eks.md) | Guide |
| Fix a problem | [Fix a problem](docs/troubleshooting.md) | Guide |
| Look up a command or an exit code | [All commands](docs/commands.md) | Reference |
| See how EDH and PAI work together | [How it works](docs/reference/architecture.md) | Reference |
| Look up a runbook step | [The setup runbook](docs/reference/setup-steps.md) | Reference |
| Check identities, tokens and permissions | [Security and identities](docs/reference/security.md) | Reference |
| Look up a setting | [Settings and choices](docs/reference/configuration.md) | Reference |
| Update, upgrade or remove PAI | [Keep it running](docs/reference/operations.md) | Reference |
| See exactly what ran live | [Live-test record](docs/reference/validation.md) | Reference |
| Test the start path on a fresh computer | [Newcomer test](tests/newcomer/README.md) | Reference |

These folders have a README for maintainers: [desktop software](desktop/README.md), [job catalog](catalog/README.md),
[run recorder](catalog/job-layer/README.md), [containers](containers/README.md),
[shared environments](env/README.md), [desktop image](images/pai-isaacsim6/README.md) and
[EDH-side Terraform](operator/README.md).
