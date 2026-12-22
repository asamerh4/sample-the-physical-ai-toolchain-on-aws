# Train a G1 humanoid robot to walk

The EDH Catalog job `isaac-lab-ppo` trains a walking policy for the Unitree G1 humanoid robot with PPO in Isaac Lab,
on one cloud GPU. Its default task, `Isaac-Velocity-Flat-G1-v0`, teaches the G1 to follow walking commands on flat
ground, and the run produces a checkpoint that the next tutorial scores. After the image pull, the smoke preset trains
for 47 s for about $0.79 and the full preset for 33 min 08 s for about $2.41, estimated from On-Demand list prices
before discounts, storage and data transfer.

You need:

- The `pai` CLI, signed in as in the [Quickstart](../../README.md#quickstart), with `isaac-lab-ppo` shown as `ready`
  by `pai edh catalog`. [Run your first GPU job](first-gpu-job.md) checks the whole path.
- AWS credentials on this computer, for the `result` line and the policy files.

## 1. Run a short smoke test

A preset sets the size of a run. Without `--preset`, the job runs `smoke`: 256 robots for 10 iterations, enough to
prove the path.

```bash
pai edh run isaac-lab-ppo --watch
```

It ends with this result line. A low reward is normal here, because the robot cannot walk yet:

```text
result   iteration 9/10, mean reward -6.07
```

## 2. Train the full policy

The full preset trains 4096 robots for 1500 iterations, with a time limit of 4 hours. Ctrl-C stops only the
watching: the run continues, and `pai edh runs watch <run id>` follows it again.

```bash
pai edh run isaac-lab-ppo --preset full --watch
```

It ends with a much higher reward, which means that the robot follows its walking commands better:

```text
result   iteration 1499/1500, mean reward 22.86
```

<!-- screenshot: train-g1-walking-portal-job.png -->

*Screenshot to come: the EDH portal's My Batch Jobs list, with your full `isaac-lab-ppo` run in the state Running and you as its owner.*

## 3. Read the run record

The run record keeps the settings, the result and the cost of the run, and names the next command.

```bash
pai edh runs show <run id>
```

The lines that matter:

```text
state         succeeded
preset        full
settings      task=Isaac-Velocity-Flat-G1-v0 num_envs=4096 max_iterations=1500 framework=rsl_rl
result        iteration 1499/1500, mean reward 22.86
cost          ~$2.41 (estimate)
next          pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch
```

The `next` line scores this policy in Isaac Lab Arena, as in [Score your G1 walking policy](score-g1-in-arena.md).

## 4. Download the policy

By default the outputs expire 14 days after the run, so download what you want to keep before then.

1. List the output files:

   ```bash
   pai edh runs artifacts <run id>
   ```

   The list shows each file with its size and its artifact: `policy`, `params` or `tensorboard`. The policy of the
   full run is the checkpoint `rsl_rl/g1_flat/<date>/model_1499.pt`.

2. Download it:

   ```bash
   pai edh runs artifacts <run id> \
     --include 'rsl_rl/g1_flat/*/model_1499.pt' \
     --download ./g1-walking
   ```

   The download ends with the number of files it wrote into `./g1-walking`.

To keep the policy past 14 days, `pai edh runs keep <run id>` copies it into the versioned models bucket, where it
outlives the expiry. That command has not run live yet.

## 5. Look at the learning curve

The run also writes TensorBoard files. This step has not run live yet, and it needs TensorBoard on your computer
(`pip install tensorboard`).

1. Download the TensorBoard files:

   ```bash
   pai edh runs artifacts <run id> \
     --include '**/events.out.tfevents.*' \
     --download ./g1-walking
   ```

2. Open them:

   ```bash
   tensorboard --logdir ./g1-walking
   ```

<!-- screenshot: train-g1-walking-tensorboard.png -->

*Screenshot to come: TensorBoard in a browser on your computer, with the mean reward of the full run rising over 1500 iterations.*

## Change the settings

Setting flags win over the preset, so `--preset full --max-iterations 3000` trains 4096 robots for 3000 iterations.
`--max-iterations` takes 1 to 100000, and `--num-envs 1024` trains fewer robots (1 to 65536). A run longer than the
full preset's 4 hours needs `--max-runtime 6h --allow-long`, up to the limit of 8 hours.

Two settings have not run live yet. `--task Isaac-Velocity-Rough-G1-v0` trains on rough ground, and `--framework skrl`
or `--framework rl_games` uses another reinforcement-learning library. Arena scores only `rsl_rl` policies.
`pai edh run isaac-lab-ppo --help` lists every setting and preset.

## If something goes wrong

- `--task: '<task>' does not match ^Isaac-[A-Za-z0-9-]+-v[0-9]+$`: task ids in the cloud image end in `-v0`, for
  example `Isaac-Velocity-Flat-G1-v0`.
- `--max-runtime 6h is above the full preset's 4h: add --allow-long`: add `--allow-long`. The limit is 8 hours.
- `run <run id> failed (timeout)`: the run hit its time limit. Raise `--max-runtime`, or train fewer iterations.
- `run <run id> failed (oom)`: the job ran out of memory. Lower `--num-envs`.
- No `result` line: set AWS credentials on this computer, for example `AWS_PROFILE`, then run
  `pai edh runs show <run id>` again.

More fixes are in [Training job problems](../troubleshooting.md#training-job-problems).
