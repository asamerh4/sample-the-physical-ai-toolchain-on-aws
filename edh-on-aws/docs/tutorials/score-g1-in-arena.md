# Score your G1 walking policy in Isaac Lab Arena

Status (2026-12-21): [tested live](../../README.md#validation-status) on AWS Batch for `arena-smoke` and
`arena-g1-velocity-eval`. The train-and-score pipeline is not tested live.

## What you get

A score for the policy from [Train a G1 humanoid robot to walk](train-g1-walking.md): four tests with
success and fall rates, and an HTML report. In the live test the scoring ran for 2 min 49 s and cost about $0.57.

Isaac Lab Arena is NVIDIA's framework for evaluating robot policies in Isaac Sim. Prices are estimates from
On-Demand list prices, before discounts, storage and data transfer.

## Before you start

- You can sign in: see [Start here](../../README.md#start-here) in the README.
- The run id of a G1 run of `isaac-lab-ppo` that succeeded in the last 14 days, ideally with the full preset.
  `pai edh runs list` shows your runs.
- `pai edh catalog` shows `arena-smoke` and `arena-g1-velocity-eval` as `ready`. If not,
  [build their images once](#build-the-arena-images-once).
- AWS credentials on this computer, to download the report
  ([what needs which](../../README.md#what-works-with-only-your-edh-sign-in)).

## Build the Arena images once

Do this once per setup, with AWS credentials, if the two entries are not `ready`.

1. Build the images with the script of the Isaac Lab component. It needs Docker, git and the AWS CLI.

   ```bash
   # not tested live
   export ECR_REPO_URI=<account>.dkr.ecr.<region>.amazonaws.com/<project_name>/isaac-lab
   export AWS_DEFAULT_REGION=<region>
   export NGC_SECRET_ID=physical-ai/ngc-api-key   # the NGC key secret from Step 2 of the Isaac Lab guide
   bash isaac-lab-on-aws/event-build-lab-images.sh
   ```

   It pushes the Arena images to your Isaac Lab repository. Its own notes say that the builds take 2 to 3 hours.
   The live test ran the same script in AWS CodeBuild.

2. Lock both images, then deploy the entries ([Deploy an entry](../training-jobs.md#deploy-an-entry)):

   ```bash
   # tested live
   pai edh admin catalog images arena-smoke arena-g1-velocity-eval --project-name <project_name> --build --write-lock
   terraform -chdir=edh-on-aws/infra apply
   ```

   Then `pai edh catalog` shows both entries as `ready`.

## Score the policy

1. Optional, once per setup: check that Isaac Sim renders on the cloud GPU.

   ```bash
   pai edh run arena-smoke --watch   # tested live
   ```

   It runs one Arena episode with cameras and sends the robot no actions. It keeps logs only, so it prints no
   result line. Its image is large (abridged output of the live test):

   ```text
   <time> RUNNING    running                      pulled in 15m31s
   <time> SUCCEEDED  exit 0                       ran 8m40s · ~$1.21
   ```

2. Score your policy with the run id of your training run.

   ```bash
   pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch   # tested live
   ```

   The plan names the checkpoint that the job reads. Each test runs 16 episodes with 16 robots at once. In the live
   test the job waited 26 min 33 s for a GPU (abridged output):

   ```text
   input     --checkpoint s3://<outputs bucket>/edh-runs/isaac-lab-ppo/<run id>/ (run <run id>)
   ...
   <time> STARTING   pulling the image            waited 26m33s for capacity
   <time> RUNNING    running                      pulled in 8m29s
   <time> SUCCEEDED  exit 0                       ran 2m49s · ~$0.57
   ```

<!-- screenshot: score-g1-in-arena-portal-job.png -->
> **Screenshot to come:** The EDH portal's My Batch Jobs list, with your `arena-g1-velocity-eval` job marked Succeeded.

3. Download the report with the run id from step 2, then open `./g1-arena/results/index.html` in a browser.

   ```bash
   pai edh runs artifacts <eval run id> --include 'results/**' --download ./g1-arena   # tested live
   ```

   The `results/` folder holds `index.html`, HTML pages in `report/`, `summary.csv` and
   `arena_experiment_result.json`.

<!-- screenshot: score-g1-in-arena-report.png -->
> **Screenshot to come:** The Arena report `results/index.html` in a browser, with the four tests and their success and fall rates.

## Read the scores

| Test | The robot is asked to | Live test result |
|---|---|---|
| `train_distribution` | Follow commands like those of its training | success 1.0, falls 0.0 |
| `forward_1p0` | Walk straight ahead at 1 m/s | success 1.0, falls 0.0 |
| `turn_in_place` | Turn on the spot | success 1.0, falls 0.0 |
| `stand_still` | Stand still and stay upright | success 1.0, falls 0.0 |

An episode succeeds when the robot does not fall and its mean velocity errors stay below 0.5 m/s and 0.8 rad/s.
In the live test the errors were 0.083 to 0.127 m/s and 0.062 to 0.077 rad/s.

Known limitation: this entry writes no run record yet, so `pai edh runs show` prints no result line. The logs and
the report are complete.

## Train and score in one command (not tested live)

The catalog pipeline `g1-velocity-train-eval` chains the full training and the scoring. Both jobs go to AWS Batch at
once, and AWS Batch starts the scoring only after the training succeeds.

```bash
pai edh pipeline run g1-velocity-train-eval --dry-run   # not tested live
pai edh pipeline run g1-velocity-train-eval --watch     # not tested live
```

The plan shows the expected and maximum cost before you confirm.

## Score a GR00T policy for the G1 with Dex3 hands (not available yet)

`arena-g1-dex3-eval` is off by default: its image needs a change to its evaluation script. It also needs an offline
archive of the Cosmos-Reason2-2B model. The pipeline `gr00t-n17-g1-train-eval` waits for it.

## Change the job

| To | Add |
|---|---|
| Run more episodes per test | `--num-episodes 32` (1 to 1000; default 16) |
| Change how many robots run at once | `--num-envs 32` (1 to 64; default 16) |
| Give it more time | `--max-runtime 2h --allow-long` (preset 1h, limit 2h) |

`--checkpoint` also takes the S3 prefix of a training run. `pai edh run arena-g1-velocity-eval --help` lists every
option.

## If something goes wrong

| You see | Do this |
|---|---|
| `arena-g1-velocity-eval is not ready on any backend` | The message gives the reason. Without the Arena images, [build them once](#build-the-arena-images-once) |
| `--checkpoint <run id> ended failed: its outputs exist only under partial/` | Use a training run that succeeded |
| `the outputs of run <run id> expired on <date>` | Train again: outputs expire after 14 days, and kept copies do not help here |
| `--checkpoint expects a rl-checkpoint with framework rsl_rl` | Train with the default `--framework rsl_rl` |

More fixes: [Training job problems](../troubleshooting.md#training-job-problems).

## Next

- [Train a UR10 robot arm to reach targets](train-ur10-reach.md)
- [Follow a run and get its results](../training-jobs.md#follow-a-run-and-get-its-results)
- [All tutorials](README.md)
