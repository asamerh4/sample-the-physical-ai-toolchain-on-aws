# Train a G1 humanoid robot to walk

Status (2026-12-21): [tested live](../../README.md#validation-status) on AWS Batch with the smoke and full presets.
The learning curve and keeping the outputs longer are not tested live.

## What you get

A walking policy for the Unitree G1 humanoid robot, trained on one cloud GPU. In the live test, after the image pull,
the smoke run trained for 47 s (about $0.79) and the full run for 33 min 08 s (about $2.41).

A policy is the trained neural network that turns what the robot senses into joint commands. The catalog entry
`isaac-lab-ppo` trains it with PPO, a reinforcement-learning method: thousands of simulated robots learn by trial and
error in Isaac Lab. Its default task, `Isaac-Velocity-Flat-G1-v0`, teaches the G1 to follow walking commands on
flat ground.

Prices are estimates from On-Demand list prices, before discounts, storage and data transfer.

## Before you start

- You can sign in: see [Start here](../../README.md#start-here) in the README.
- You ran [your first GPU job](first-gpu-job.md), and `pai edh catalog` shows `isaac-lab-ppo` as `ready`.
- AWS credentials on this computer, to see the `result` line and the policy files
  ([what needs which](../../README.md#what-works-with-only-your-edh-sign-in)).

## Train the policy

1. Run the smoke preset first. A preset is the size of a run: `smoke` is a short test, `full` is the real run.

   ```bash
   pai edh run isaac-lab-ppo --watch   # tested live
   ```

   Without `--preset`, the entry runs `smoke`: 256 robots for 10 iterations. In the live test it trained for 47 s
   after the image pull. Its result line:

   ```text
   result   iteration 9/10, mean reward -6.07
   ```

   A low reward is normal here. The smoke run proves the path; the robot cannot walk yet.

2. Train the real policy. Ctrl-C stops only the watching: the run continues, and `pai edh runs watch <run id>`
   follows it again.

   ```bash
   pai edh run isaac-lab-ppo --preset full --watch   # tested live
   ```

   The full preset trains 4096 robots for 1500 iterations, with a time limit of 4 hours. In the live test it trained
   for 33 min 08 s. Its result line:

   ```text
   result   iteration 1499/1500, mean reward 22.86
   ```

   A higher reward means that the robot follows its walking commands better: 22.86 here, against -6.07 for the
   smoke run.

<!-- screenshot: train-g1-walking-portal-job.png -->
> **Screenshot to come:** The EDH portal's My Batch Jobs list, with your full `isaac-lab-ppo` run in the state Running and you as its owner.

3. Read the run record of the full run, and its next step.

   ```bash
   pai edh runs show <run id>   # tested live
   ```

   Abridged output:

   ```text
   entry         isaac-lab-ppo
   state         succeeded
   preset        full
   runtime       33m08s
   settings      task=Isaac-Velocity-Flat-G1-v0 num_envs=4096 max_iterations=1500 framework=rsl_rl
   result        iteration 1499/1500, mean reward 22.86
   cost          ~$2.41 (estimate)
   next          pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch
   ```

   The `next` line is the command of the next tutorial: it scores this policy.

> **Warning:** By default, the outputs expire 14 days after the run. Download the files you want to keep before then.

4. List the output files, then download the policy.

   ```bash
   pai edh runs artifacts <run id>   # tested live
   pai edh runs artifacts <run id> --include 'rsl_rl/g1_flat/*/model_1499.pt' --download ./g1-walking   # tested live
   ```

   The list shows each file with its size and its artifact: `policy`, `params` or `tensorboard`. The policy of the
   full run is `rsl_rl/g1_flat/<date>/model_1499.pt`, a checkpoint: a saved copy of the policy. The download ends
   with the number of files it wrote into `./g1-walking`.

## Go further (not tested live)

- See the learning curve. Download the TensorBoard files of the run and open them with TensorBoard
  (`pip install tensorboard`):

  ```bash
  pai edh runs artifacts <run id> --include '**/events.out.tfevents.*' --download ./g1-walking   # not tested live
  tensorboard --logdir ./g1-walking   # not tested live
  ```

- Keep the policy past 14 days: `pai edh runs keep <run id>` copies it into the versioned models bucket, so it
  outlives the expiry.

<!-- screenshot: train-g1-walking-tensorboard.png -->
> **Screenshot to come:** TensorBoard in a browser on your computer, with the mean reward of the full run rising over 1500 iterations.

## Change the job

| To | Add |
|---|---|
| Train for more or fewer iterations | `--max-iterations 3000` (1 to 100000) |
| Use fewer or more robots | `--num-envs 1024` (1 to 65536) |
| Give a long run more time | `--max-runtime 6h --allow-long` (full preset 4h, limit 8h) |
| Walk on rough ground | `--task Isaac-Velocity-Rough-G1-v0` (not tested live) |
| Use another reinforcement-learning library | `--framework skrl` or `--framework rl_games` (not tested live; Arena scores `rsl_rl` only) |

Setting flags win over the preset: `--preset full --max-iterations 3000` trains 4096 robots for 3000 iterations.
`pai edh run isaac-lab-ppo --help` lists every setting and preset.

## If something goes wrong

| You see | Do this |
|---|---|
| `--task: '<task>' does not match ^Isaac-[A-Za-z0-9-]+-v[0-9]+$` | Task ids in the cloud image end in `-v0`, for example `Isaac-Velocity-Flat-G1-v0` |
| `--max-runtime 6h is above the full preset's 4h: add --allow-long` | Add `--allow-long`. The limit is 8 hours |
| `run <run id> failed (timeout)` | The run hit its time limit: raise `--max-runtime`, or train fewer iterations |
| `run <run id> failed (oom)` | The job ran out of memory: lower `--num-envs` |
| No `result` line | Set AWS credentials on this computer, for example `AWS_PROFILE`, then run `pai edh runs show <run id>` again |

More fixes: [Training job problems](../troubleshooting.md#training-job-problems).

## Next

- [Score your G1 walking policy in Isaac Lab Arena](score-g1-in-arena.md)
- [Follow a run and get its results](../training-jobs.md#follow-a-run-and-get-its-results)
- [All tutorials](README.md)
