# Train a UR10 robot arm to reach targets

The EDH Catalog job `isaac-lab-ppo`, run with the UR10 reach task, trains a policy that moves the tip of a Universal
Robots UR10 arm to target poses, with 4096 simulated arms on one cloud GPU. You then save the same job as your team's
own EDH Catalog job. After the image pull, the training runs for 9 min 26 s and costs about $0.85, estimated from
On-Demand list prices before discounts, storage and data transfer.

You need:

- The `pai` CLI, signed in as in the [Quickstart](../../README.md#quickstart), with `isaac-lab-ppo` shown as `ready`
  by `pai edh catalog`. [Run your first GPU job](first-gpu-job.md) checks this.
- AWS credentials on this computer, for the `result` line and the policy files.
- For your team's own job, the AWS identity that applies `edh-on-aws/infra` with Terraform.

## 1. Train the arm

`--task` picks the UR10 reach task, `--preset full` trains 4096 arms at once, and `--max-iterations 1000` replaces
the default of 1500.

```bash
pai edh run isaac-lab-ppo \
  --task Isaac-Reach-UR10-v0 \
  --preset full --max-iterations 1000 \
  --watch
```

The run ends with:

```text
<time> SUCCEEDED  exit 0                       ran 9m26s · ~$0.85
result   iteration 999/1000, mean reward 0.38
outputs  s3://<outputs bucket>/edh-runs/isaac-lab-ppo/<run id>/  (expires <date>)
```

## 2. Find the trained policy

The run id is the first line that step 1 printed.

```bash
pai edh runs artifacts <run id>
```

The policy is `rsl_rl/reach_ur10/<date>/model_999.pt`. By default, outputs expire 14 days after the run.

<!-- screenshot: train-ur10-reach-portal-job.png -->

*Screenshot to come: the EDH portal's My Batch Jobs list, with your UR10 `isaac-lab-ppo` run in the state Succeeded and you as its owner.*

## 3. Describe the job as your team's own

Your team keeps its own EDH Catalog jobs in its fork, in a folder called an overlay. This one extends `isaac-lab-ppo`
and changes only the defaults of two settings, the task and the number of iterations.

At the root of your clone, create `team-catalog/overlay.yaml` and `team-catalog/entries/isaac-lab-ppo-ur10-reach.yaml`
as in step 1 of [Bring your own job into the catalog](../catalog-onboarding.md), which has both files in full. The
lines of the job file that matter:

```yaml
id: isaac-lab-ppo-ur10-reach
extends: isaac-lab-ppo
settings:
  task: {default: Isaac-Reach-UR10-v0}
  max_iterations: {default: 1000}
```

## 4. Check and compile the overlay

The team's lock, `team-catalog/catalog.lock.json`, is the compiled list of the built-in jobs and your own. Terraform
deploys it in step 5, and the CLI reads it in step 6. Run both commands from the root of your clone.

1. Check the overlay. It prints `ok`.

   ```bash
   pai edh catalog validate --overlay team-catalog
   ```

2. Compile the lock. It prints `wrote` with the path and the digest of the lock.

   ```bash
   pai edh catalog compile --overlay team-catalog \
     --out team-catalog/catalog.lock.json
   ```

## 5. Deploy the lock

Deploying registers your team's job with AWS Batch. Do this now and after each change of the overlay. No EDH change
and no new setup step are needed.

1. Edit `edh-on-aws/infra/terraform.tfvars` and add the full path of the lock:

   ```hcl
   catalog_lock_path = "/path/to/team-catalog/catalog.lock.json"
   ```

2. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

   In the reference deployment the apply added 4 resources, among them the job definition and the job role of the
   new job, and changed 2.

## 6. Run your team's job

1. Point the CLI at the lock. While the variable is set, `pai edh catalog` also lists your team's job.

   ```bash
   export PAI_EDH_CATALOG_LOCK=/path/to/team-catalog/catalog.lock.json
   ```

2. Submit the job. It prints the run id and `Submitted. Follow it with: pai edh runs watch <run id>`.

   ```bash
   pai edh run isaac-lab-ppo-ur10-reach --yes
   ```

3. Follow the run to its end:

   ```bash
   pai edh runs watch <run id>
   ```

   Without `--preset` it runs the smoke preset, which trains for 42 s and ends with the result
   `iteration 9/10, mean reward -1.60`.

<!-- screenshot: train-ur10-reach-catalog.png -->

*Screenshot to come: a terminal with the output of `pai edh catalog`, listing your team's job `isaac-lab-ppo-ur10-reach` as ready next to `isaac-lab-ppo`.*

## Change the settings

Your team's job takes the same flags as `isaac-lab-ppo`. `--max-iterations 2000` trains for more or fewer iterations
(1 to 100000), and `--num-envs 1024` trains fewer arms at once (1 to 65536). A run longer than the full preset's 4
hours needs `--max-runtime 6h --allow-long`, up to the limit of 8 hours. `--preset full` runs your team's job at full
size, 4096 arms for 1000 iterations, which has not run live yet. `pai edh run isaac-lab-ppo-ur10-reach --help` lists
every flag.

## If something goes wrong

- A Franka task such as `Isaac-Lift-Cube-Franka-v0` fails with `FileNotFoundError`: this is known. The cloud image
  looks for the Franka model at a path that NVIDIA no longer serves. Train Franka [on your desktop](desktop-train-and-watch.md).
- `unknown catalog entry "isaac-lab-ppo-ur10-reach"`: this shell does not point at the team's lock. Set
  `PAI_EDH_CATALOG_LOCK` again.
- `no job catalog lock at <path>`: fix the path, or compile the lock first (step 4).
- `isaac-lab-ppo-ur10-reach is not ready on any backend`: the lock is not deployed yet. Do step 5.
- `validate` or `compile` prints findings: fix the file and line that it names. After you change the job, raise its
  `version` when `compile` asks.

More fixes are in [Training job problems](../troubleshooting.md#training-job-problems).
