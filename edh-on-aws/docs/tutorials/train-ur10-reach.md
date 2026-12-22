# Train a UR10 robot arm to reach targets

Status (2026-12-21): [tested live](../../README.md#validation-status) on AWS Batch, with the built-in entry and as a
team entry.

## What you get

A policy that moves the tip of a Universal Robots UR10 arm to target poses, trained with 4096 simulated arms on one
cloud GPU. In the live test the training ran for 9 min 26 s after the image pull and cost about $0.85.

Then you save the same job as your team's own catalog entry. Prices are estimates from On-Demand list prices, before
discounts, storage and data transfer.

## Before you start

- You can sign in: see [Start here](../../README.md#start-here) in the README.
- `pai edh catalog` shows `isaac-lab-ppo` as `ready`. [Run your first GPU job](first-gpu-job.md) checks this.
- AWS credentials on this computer, to see the `result` line and the policy files
  ([what needs which](../../README.md#what-works-with-only-your-edh-sign-in)).
- For the team entry: the AWS identity that applies `edh-on-aws/infra` with Terraform.

## Train the arm

1. Start the training. `--task` picks the UR10 reach task, `--preset full` trains 4096 arms at once, and
   `--max-iterations 1000` replaces the default of 1500.

   ```bash
   pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000 --watch   # tested live
   ```

   In the live test it ended like this:

   ```text
   <time> SUCCEEDED  exit 0                       ran 9m26s · ~$0.85
   result   iteration 999/1000, mean reward 0.38
   outputs  s3://<outputs bucket>/edh-runs/isaac-lab-ppo/<run id>/  (expires <date>)
   ```

2. Find the trained policy in the outputs.

   ```bash
   pai edh runs artifacts <run id>   # tested live
   ```

   The policy is `rsl_rl/reach_ur10/<date>/model_999.pt`. By default, outputs expire 14 days after the run.

<!-- screenshot: train-ur10-reach-portal-job.png -->
> **Screenshot to come:** The EDH portal's My Batch Jobs list, with your UR10 `isaac-lab-ppo` run in the state Succeeded and you as its owner.

## Save it as your team's own entry

A team entry is a catalog entry that your team keeps in its own fork, in a folder called an overlay. This one
extends the built-in entry and changes two defaults. Here are the lines that matter; the full file and the
walkthrough are in [Bring your own job into the catalog](../catalog-onboarding.md):

```yaml
id: isaac-lab-ppo-ur10-reach
extends: isaac-lab-ppo
settings:
  task: {default: Isaac-Reach-UR10-v0}
  max_iterations: {default: 1000}
```

3. Write the two files of the walkthrough's step 1 into a folder `team-catalog` at the root of your clone. Then
   check and compile them, from the root of your clone.

   ```bash
   pai edh catalog validate --overlay team-catalog                                       # tested live
   pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json   # tested live
   ```

   `validate` prints `ok`. `compile` writes the team's lock, `team-catalog/catalog.lock.json`: the compiled list of
   the built-in entries and your own. It prints `wrote` with the path and the digest of the lock.

4. Deploy the lock, now and after each change of the overlay. Add this line to `edh-on-aws/infra/terraform.tfvars`,
   with the full path of your `team-catalog` folder, then apply:

   ```hcl
   catalog_lock_path = "/path/to/team-catalog/catalog.lock.json"
   ```

   ```bash
   terraform -chdir=edh-on-aws/infra apply   # tested live
   ```

   In the live test the apply added 4 resources, among them the entry's job definition and job role, and changed 2.
   No EDH change and no new setup step are needed.

5. Point the CLI at the lock, then run the team entry.

   ```bash
   export PAI_EDH_CATALOG_LOCK=/path/to/team-catalog/catalog.lock.json   # tested live
   pai edh run isaac-lab-ppo-ur10-reach --yes                            # tested live
   ```

   It prints the run id and `Submitted. Follow it with: pai edh runs watch <run id>`. Run that command (tested
   live) to follow the run to its end.

   Without `--preset` it runs the smoke preset: in the live test it trained for 42 s, with the result
   `iteration 9/10, mean reward -1.60`. While the variable is set, `pai edh catalog` also lists your team entry.

<!-- screenshot: train-ur10-reach-catalog.png -->
> **Screenshot to come:** A terminal with the output of `pai edh catalog`, listing your team entry `isaac-lab-ppo-ur10-reach` as ready next to `isaac-lab-ppo`.

## Change the job

| To | Add |
|---|---|
| Train for more or fewer iterations | `--max-iterations 2000` (1 to 100000) |
| Train fewer arms at once | `--num-envs 1024` (1 to 65536) |
| Run the team entry at full size | `--preset full` (4096 arms, 1000 iterations; not tested live) |
| Give a long run more time | `--max-runtime 6h --allow-long` (full preset 4h, limit 8h) |

The team entry takes the same flags as the built-in entry. `pai edh run isaac-lab-ppo-ur10-reach --help` lists them.

## If something goes wrong

| You see | Do this |
|---|---|
| A Franka task such as `Isaac-Lift-Cube-Franka-v0` fails with `FileNotFoundError` | Known: the cloud image looks for the Franka model at a path that NVIDIA no longer serves. Train Franka [on your desktop](desktop-train-and-watch.md) |
| `unknown catalog entry "isaac-lab-ppo-ur10-reach"` | This shell does not point at the team's lock: set `PAI_EDH_CATALOG_LOCK` again |
| `no job catalog lock at <path>` | Fix the path, or compile the lock first (step 3) |
| `isaac-lab-ppo-ur10-reach is not ready on any backend` | The lock is not deployed yet: do step 4 |
| `validate` or `compile` prints findings | Fix the file and line that it names. After you change the entry, raise its `version` when `compile` asks |

More fixes: [Training job problems](../troubleshooting.md#training-job-problems).

## Next

- [Train robot arms on your GPU desktop and watch them learn](desktop-train-and-watch.md)
- [Bring your own job into the catalog](../catalog-onboarding.md)
- [All tutorials](README.md)
