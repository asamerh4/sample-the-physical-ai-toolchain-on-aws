# Score your G1 walking policy in Isaac Lab Arena

The EDH Catalog job `arena-g1-velocity-eval` scores the policy from
[Train a G1 humanoid robot to walk](train-g1-walking.md) in Isaac Lab Arena, NVIDIA's framework for evaluating robot
policies in Isaac Sim. It runs four tests and produces their success and fall rates and an HTML report. After the wait
for a GPU and the image pull, the scoring runs for 2 min 49 s and costs about $0.57, estimated from On-Demand list
prices before discounts, storage and data transfer.

You need:

- The `pai` CLI, signed in as in the [Quickstart](../../README.md#quickstart).
- The run id of a G1 run of `isaac-lab-ppo` that succeeded in the last 14 days, ideally with the full preset.
  `pai edh runs list` shows your runs.
- `arena-smoke` and `arena-g1-velocity-eval` shown as `ready` by `pai edh catalog`. If they are not, an
  administrator [builds the Arena images once](#build-the-arena-images-once).
- AWS credentials on this computer, to download the report.

## 1. Check that Isaac Sim renders on the cloud GPU

This is optional and needed once per setup. `arena-smoke` runs one Arena episode with cameras and sends the robot no
actions. It keeps logs only, so it prints no result line.

```bash
pai edh run arena-smoke --watch
```

Its image is large, so the pull takes longer than for the other jobs. The run ends with:

```text
<time> RUNNING    running                      pulled in 15m31s
<time> SUCCEEDED  exit 0                       ran 8m40s · ~$1.21
```

## 2. Score the policy

Pass the run id of your training run. Each of the four tests runs 16 episodes with 16 robots at once.

```bash
pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch
```

The plan's `input` line names the checkpoint that the job reads. After the wait for a GPU, which varies, the run ends
like this:

```text
input     --checkpoint s3://<outputs bucket>/edh-runs/isaac-lab-ppo/<run id>/ (run <run id>)
<time> STARTING   pulling the image            waited 26m33s for capacity
<time> RUNNING    running                      pulled in 8m29s
<time> SUCCEEDED  exit 0                       ran 2m49s · ~$0.57
```

<!-- screenshot: score-g1-in-arena-portal-job.png -->

*Screenshot to come: the EDH portal's My Batch Jobs list, with your `arena-g1-velocity-eval` job marked Succeeded.*

## 3. Download and open the report

`<eval run id>` is the run id that step 2 printed first.

```bash
pai edh runs artifacts <eval run id> \
  --include 'results/**' \
  --download ./g1-arena
```

Open `./g1-arena/results/index.html` in a browser. The `results/` folder also holds HTML pages in `report/`,
`summary.csv` and `arena_experiment_result.json`.

<!-- screenshot: score-g1-in-arena-report.png -->

*Screenshot to come: the Arena report `results/index.html` in a browser, with the four tests and their success and fall rates.*

## 4. Read the scores

The four tests ask the robot to follow commands like those of its training (`train_distribution`), to walk straight
ahead at 1 m/s (`forward_1p0`), to turn on the spot (`turn_in_place`) and to stand still and stay upright
(`stand_still`). An episode succeeds when the robot does not fall and its mean velocity errors stay below 0.5 m/s and
0.8 rad/s.

The full G1 policy of the previous tutorial scored a success rate of 1.0 and a fall rate of 0.0 in all four tests,
with velocity errors of 0.083 to 0.127 m/s and 0.062 to 0.077 rad/s.

This job writes no run record yet, so `pai edh runs show` prints no result line for it. The logs and the report are
complete.

## Train and score in one command

The pipeline `g1-velocity-train-eval` chains the full training and the scoring. Both jobs go to AWS Batch at once,
and AWS Batch starts the scoring only after the training succeeds. The pipeline has not run live yet.

1. Check the plan:

   ```bash
   pai edh pipeline run g1-velocity-train-eval --dry-run
   ```

2. Run it. The plan shows the expected and maximum cost before you confirm.

   ```bash
   pai edh pipeline run g1-velocity-train-eval --watch
   ```

A second Arena job, `arena-g1-dex3-eval`, scores a GR00T policy for the G1 with Dex3 hands. It is not available yet
and is off by default, because its image needs a change to its evaluation script. It also needs an offline archive of
the Cosmos-Reason2-2B model. The pipeline `gr00t-n17-g1-train-eval` waits for it.

## Change the settings

`--num-episodes 32` runs more episodes per test (1 to 1000, default 16). `--num-envs 32` changes how many robots run
at once (1 to 64, default 16). `--max-runtime 2h --allow-long` gives the job more time than the preset's 1 hour, up
to the limit of 2 hours. `--checkpoint` also takes the S3 prefix of a training run.
`pai edh run arena-g1-velocity-eval --help` lists every option.

## If something goes wrong

- `arena-g1-velocity-eval is not ready on any backend`: the message gives the reason. Without the Arena images,
  [build them once](#build-the-arena-images-once).
- `--checkpoint <run id> ended failed: its outputs exist only under partial/`: use a training run that succeeded.
- `the outputs of run <run id> expired on <date>`: train again. Outputs expire after 14 days, and kept copies do not
  help here.
- `--checkpoint expects a rl-checkpoint with framework rsl_rl`: train with the default `--framework rsl_rl`.

More fixes are in [Training job problems](../troubleshooting.md#training-job-problems).

## Build the Arena images once

An administrator does this once per setup, with AWS credentials, when the two Arena jobs are not `ready`. The build
needs Docker, git and the AWS CLI, and [the script's own notes](../../../isaac-lab-on-aws/event-build-lab-images.sh)
say that it takes 2 to 3 hours. Running it from a workstation has not been tested. The same script has run in AWS
CodeBuild.

1. Set the script's inputs. `<project name>` is the `project_name` of your PAI Toolchain components, `physical-ai` by
   default. `NGC_SECRET_ID` names the NGC API key secret from step 8 of the
   [one-time setup](../one-time-setup.md#8-deploy-the-foundation-and-isaac-lab-on-the-pai-toolchains-network).

   ```bash
   export ECR_REPO_URI=<account id>.dkr.ecr.<region>.amazonaws.com/<project name>/isaac-lab
   export AWS_DEFAULT_REGION=<region>
   export NGC_SECRET_ID=physical-ai/ngc-api-key
   ```

2. Build the images with the Isaac Lab component's script. It pushes the Arena images to your Isaac Lab repository.

   ```bash
   bash isaac-lab-on-aws/event-build-lab-images.sh
   ```

3. Lock both images:

   ```bash
   pai edh admin catalog images arena-smoke arena-g1-velocity-eval \
     --project-name <project name> \
     --build --write-lock
   ```

4. Deploy the two jobs, as described in [Training jobs](../training-jobs.md#deploy-an-entry):

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

   `pai edh catalog` then shows both jobs as `ready`.
