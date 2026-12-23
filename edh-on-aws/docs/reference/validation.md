# Validation record

This page records what ran live, how long it took, what it cost, what failed and why, and what has not run yet. The
checks at the end test your own deployment.

## The test setup

The live runs from 2026-12-17 to 2026-12-21 used one test setup. It had one AWS account and Region with an EDH
26.11.0 cluster, with the PAI Toolchain inside EDH's network, which is the default. AWS Batch ran on g6e.4xlarge
instances, each with one NVIDIA L40S GPU. The desktop was one G7 desktop (g7.8xlarge, NVIDIA RTX PRO 4500 with
32 GB) on EDH's Ubuntu 24.04 stack. The EKS test used one Amazon EKS cluster on Kubernetes 1.37.

Tested live means that a step ran on real AWS infrastructure with that EDH 26.11.0 cluster and passed. Not run live
means that no live run is recorded; offline tests may still cover it.

Prices are On-Demand list prices before discounts, storage and data transfer, so treat them as estimates. Times
include the wait for GPU capacity, which varies, and g6e capacity was scarce during the tests. Your account and
cluster differ, so run the [checks at the end](#check-a-new-deployment-yourself) on your own deployment.

## The one-time setup

The [one-time setup](../one-time-setup.md) ran from 2026-12-18 to 2026-12-21.

`edh-on-aws/infra` was applied several times. It created the PAI Toolchain's subnets, the desktop software, the
training resources and the files of the setup runbook in `edh-on-aws/infra/build/`. `edh-on-aws/operator` made the
AWS changes on EDH's side: the PAI Toolchain's address range on EDH's network, the guardrail on eight EDH roles, the
Batch submit policy and the desktop-role policies. The guardrail is a deny-only policy that stops EDH's account-wide
roles from changing the PAI Toolchain's tagged resources.

`foundation/infra`, the PAI Toolchain's base layer of buckets, image repositories and roles, ran with
`network_mode = "existing"` on the PAI Toolchain's subnets in EDH's network. `isaac-lab-on-aws/infra` and
`isaac-gr00t-on-aws/infra` were deployed together with `enable_batch = true`, and their images were built with AWS
CodeBuild.

`pai edh admin catalog images <entry ids> --build --write-lock`, followed by another apply of `edh-on-aws/infra`,
prepared the Isaac Lab, GR00T N1.7 and Arena images and their job definitions. The Hugging Face token for GR00T
worked once it was mapped with `catalog_secrets`.

## Sign-in and checks

`pai edh login` with a password and a certificate pin, the fingerprint of the portal's certificate, worked. Later
sign-ins needed no flags. `pai edh login --token-stdin`, with a token on standard input, worked in the newcomer test.

With an EDH sign-in only and no AWS credentials, `pai edh whoami`, `catalog`, `run <entry> --dry-run`,
`run <entry>`, `runs list`, `runs show`, `eks clusters`, `desktop list` and `batch queues` all worked.
`pai edh doctor --aws` passed its 29 checks. On the desktop, `pai edh login` took its settings from
`/etc/pai/config.json`.

The [newcomer test](../../tests/newcomer/) runs the start path on a throwaway Ubuntu 24.04 EC2 instance with
no inbound access. It works as an ordinary user, with AWS credentials switched off. Its last recorded run passed every
step. `pip install -e .` took 31 s, and `pai edh doctor` passed in 3 s. The token sign-in, `whoami`, the desktop
project setting with `pai config set`, `tree`, `catalog`, the `gpu-check` dry run and a team EDH Catalog job took 0
to 2 s each. The whole run took about 5 minutes, including creating and removing the instance.

## Desktops and their software

A G7 desktop created in the EDH portal, on EDH's Ubuntu 24.04 stack, came up with the GPU driver that EDH installed.
From the engineer's computer, `pai edh desktop install <desktop>` ran all five stages (base, Isaac Sim, Isaac Lab,
containers, pai CLI) and the verify step. Isaac Sim took about 6 minutes. The same install again, with nothing to
change, took under 2 minutes. `--dry-run` printed the plan and changed nothing.

The smoke test, `pai edh desktop install <desktop> --smoke --accept-eula`, started Isaac Sim headless and trained
`Isaac-Cartpole-Direct` with Isaac Lab. On the desktop, Isaac Lab trained `Isaac-Lift-Franka` with 64 environments:
5 iterations without a viewer, and 300 in the Newton viewer at about 26 frames per second. On 2026-12-23,
`Isaac-Reach-UR10` trained there with 64 environments for 300 iterations in the Newton viewer in 3.9 minutes, while
a second `Isaac-Lift-Franka` run with 64 environments trained in another viewer (5.2 minutes); both started from
terminals in the desktop's DCV session. This short UR10 run ended at a mean reward of -3.75, because the task's motion
penalties grow during training; the cloud run's 1,000 iterations reached 0.38. With 4,096 environments and no viewer,
1,000 iterations on the desktop took 8.3 minutes at about 293,000 steps per second and reached 0.25.

On the desktop, `pai edh runs artifacts --download` fetched the cloud run's UR10 checkpoint through the desktop's
machine role, and Isaac Lab's play.py played it in the Newton viewer and exported it: the checkpoint of the cloud
image's Isaac Lab 3.0.0-beta2 loads in 3.0.0. In Isaac Sim 6.2, the testbed
`edh-on-aws/examples/isaac-sim-testbed/ur10_policy_testbed.py` drove a UR10 with that policy in real time: 13 targets
in a row ended 0.4 to 2.0 cm and 1 to 7 degrees from the target. A policy trained on the desktop for any target
orientation (roll, pitch and yaw each -180 to 180 degrees, through Isaac Lab overrides, 2,000 iterations with 4,096
environments in Isaac Sim's PhysX in 40 minutes) brought 56 of 62 free-rotation targets within 5 cm and 53 within 15
degrees in the same testbed.

The install gives the desktop owner the Isaac Sim and Isaac Lab folders. This is intended: the owner has full control
of the desktop.

## Training through EDH on AWS Batch

These runs went through EDH to the PAI Toolchain's AWS Batch queues on 2026-12-21. A preset sets a job's size: smoke
is a short test, full a real run. Where it was measured, the image pull took 7.5 to 8.5 minutes, and 15 min 31 s for
the larger image of `arena-smoke`. "Ran" is the time after the image pull, and every cost is an estimate.

`gpu-check` printed "GPU NVIDIA L40S, CUDA 12.8" after about 1 minute of capacity wait and seconds of running, for
about $0.43. `gpu-check-gr00t` passed on the GR00T compute (NVIDIA L40S); its time was not recorded.

`isaac-lab-ppo` with the smoke preset trains the G1 humanoid to walk, with 256 environments and 10 iterations. It ran
47 s to "iteration 9/10, mean reward -6.07", uploaded `model_0.pt` and `model_9.pt`, and cost about $0.79. With
`--preset full`, 4096 environments and 1500 iterations, it ran 33 min 08 s to "iteration 1499/1500, mean reward
22.86" and `model_1499.pt`, for about $2.41.

`isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000` ran 9 min 26 s to "iteration
999/1000, mean reward 0.38" and `model_999.pt`, for about $0.85.

`gr00t-n17-finetune --embodiment ur3` on the UR3 dataset, with the smoke preset of 15 steps, printed "embodiment ur3,
15 steps" and wrote 35.5 GiB of outputs. It took about 17 minutes end to end.

`arena-smoke`, one Isaac Lab Arena episode with cameras, rendered with Isaac Sim on the job's GPU. It ran 8 min 40 s,
for about $1.21, and kept logs only. `arena-g1-velocity-eval --checkpoint <run id>`, on the full G1 run, waited
26 min 33 s for capacity and ran 2 min 49 s, for about $0.57. Its four Arena runs all had a success rate of 1.0 and a
fall rate of 0.0.

Each cost is what the CLI printed at the end of the run. It prices the running time plus the image pull at the
On-Demand list price. Where the CLI did not see the pull, it counts the job's start-up allowance instead, 15 minutes
for `isaac-lab-ppo`. Before a run, `pai edh catalog` and the dry run add the full allowance to the expected time. For
`gpu-check`, they show about $0.85, an estimate.

## Run records and results

The run record is what the CLI saves about a run. Across the runs above, the run records named the EDH user as the
owner, and the EDH portal's AWS Batch page listed the jobs for that user. `--watch` exited 0 when a run succeeded and
non-zero when it failed.

`pai edh runs list`, `show`, `watch`, `logs`, `artifacts` and `cancel` ran with explicit run ids, and so did their
options `--entry`, `--since`, `--tail`, `--include` and `--download`. A canceled job uploaded its outputs so far.
`pai edh runs show` of a G1 training run prints the next step,
`pai edh run arena-g1-velocity-eval --checkpoint <run id> --watch`. Without AWS credentials, `runs show` has no result
line, because the result is in the run record in Amazon S3.

Two known limits remain. `arena-g1-velocity-eval` writes no run record yet, because the image's Python cannot use its
boto3 in isolated mode. Its logs and its report (`results/index.html`) are complete, with mean velocity errors of
0.083 to 0.127 (linear) and 0.062 to 0.077 (angular). `arena-smoke` keeps logs only, because its image has no run
recorder, the small layer that saves a record, logs and outputs.

## A team's own EDH Catalog job

The walkthrough in [bring your own job into the catalog](../catalog-onboarding.md) ran live on 2026-12-21. It used
the team job `isaac-lab-ppo-ur10-reach`, which sets the UR10 reach task as its default.

`pai edh catalog validate --overlay team-catalog` and
`pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json` passed, here and in the
newcomer test. The apply of `edh-on-aws/infra` with the team's lock (`catalog_lock_path`) added 4 resources and
changed 2, with no change on EDH's side and no new setup step. `pai edh run isaac-lab-ppo-ur10-reach --yes`, with the
smoke preset, ran 42 s to "iteration 9/10, mean reward -1.60". It uploaded `model_0.pt`, `model_9.pt` and `params/`.

## Amazon EKS

The EKS test ran on 2026-12-21, on an EKS cluster of the PAI Toolchain on Kubernetes 1.37 that the Cosmos cluster
root (`cosmos-on-aws/infra`) created. Its node pool is the cluster's GPU node group for EDH jobs. Four applies ran in
order: `edh-on-aws/infra`, the cluster root, `edh-on-aws/eks`, then the cluster root again with EDH's visibility tag.
`pai edh init --refresh` then wrote the team's EKS settings; its exact options are not recorded.
`pai edh eks clusters` showed the cluster as ready, with its job profiles.

`pai edh run gpu-check --backend eks --watch` printed "GPU NVIDIA L40S, CUDA 12.8". The node pool scaled up from
zero in 13 min 36 s, mostly a wait for g6e capacity. The job ran 3 s, for about $0.75, which covers the node only.

The admission policies, the rules that complete and check each job, covered the GPU limit, the pool, tolerations, the
deadline, retries, and a service account without an API token. The EKS jobs page of the EDH portal lists the job
under `?namespace=edh-jobs`; without that query string, the list looks empty.

During the test, the cluster's API endpoint was public and limited to a single address. The cluster root requires an
explicit address list, empty for a private-only endpoint, and refuses a list that opens the endpoint to every address.

## Cosmos

<!-- cosmos-status -->
Cosmos 3 Nano through EDH ran live once, on 2026-12-22: `pai edh run cosmos3-nano-generate` through the EKS front
door, on a g6e.8xlarge (L40S, 46 GB). It waited 23 min 13 s for a GPU, then ran 29 min 22 s for about $3.47. Of that,
17 min went to streaming and checking the 53.8 GB weights archive, 50 s to starting the model server, and 11 min 21 s
to generating 189 frames at 1280x720 (35 steps); the rest was the upload. GPU memory peaked at 43.0 GB.
`pai edh runs show` and `pai edh runs artifacts --download` worked for this EKS run. On 2026-12-23 it ran with a clip
from Isaac Lab as the reference (`--input-clip`): it waited 4 min 3 s for a GPU and generated 189 frames at 1280x720
in 681 s. A third run, with a clip from the Isaac Sim testbed, generated 189 frames in 651 s; its model restore took
19 min, and the job 31 min.

The Cosmos setup before it also ran live. The job image built in 6.5 min in the Cosmos image build project. The
weights build staged the archive in 8 min 20 s, after the two gated guardrail licences were accepted.

## Failed live, and why

`isaac-lab-ppo --task Isaac-Lift-Cube-Franka-v0` failed on AWS Batch. The job image's Isaac Lab 3.0.0-beta2 looks for
the Franka model at a path that NVIDIA's asset server no longer serves. The UR10 reach task works in the cloud, and
`Isaac-Lift-Franka` and `Isaac-Reach-UR10` work on the desktop's Isaac Lab 3.0.0.

The Kit viewer on the G7 desktop (`--visualizer kit`) crashed after about 26 s with CUDA error 719 on the NVIDIA RTX
PRO 4500. `--visualizer newton_gl` works, and so does training without a viewer.

`pai groot upload` failed for the UR3 dataset, because this older command of the PAI Toolchain looks for the earlier
CloudFormation Foundation stack. `aws s3 sync` works instead, as in [the UR3 example](../example-ur3-arm.md).

Task ids on the desktop's Isaac Lab 3.0.0 have no `-v0` suffix. The cloud image's Isaac Lab 3.0.0-beta2 keeps it.

## Defects the live runs found, all fixed

The offline checks missed these defects. Each is fixed in the code or in the documented setup.

**Deployment.** AWS Systems Manager refused step names with hyphens in the desktop documents, so the step names now
use underscores. `edh-on-aws/operator` could not attach one policy to several EDH roles; now it can. The Foundation
had no mode for an existing network, and `network_mode = "existing"` now puts it on the PAI Toolchain's subnets in
EDH's network. The desktop's pai CLI stage fetched Git LFS data; it now checks out the CLI without that data. The
verify step ran each check's description instead of its command; it now runs the command.

**Training.** AWS Batch also checks `batch:TagResource` on the job queue and the job definition, and the definition
by name. The submit policy now allows them, limited to EDH's two tag keys and the PAI Toolchain's name prefix.
`pai edh runs logs` failed for a job that had not started; it now says that the run has no log lines yet. The first
GR00T run got HTTP 401 from Hugging Face. The fix is to map the token with `catalog_secrets` and to accept the license
of `nvidia/Cosmos-Reason2-2B` with that Hugging Face account.

**EKS.** The API server refused both admission policies, for CEL literals of mixed types and for JSONPatch outside the
mutation. Mixed values are now typed explicitly, and only the mutation builds JSONPatch values. Kubernetes refused the
completed Job, because `podReplacementPolicy` clashed with the pod failure policy; the mutation now sets
`podReplacementPolicy` to `Failed`. The job-seconds cap of 86400 was below the catalog's 24-hour job plus its start-up
time, so the default cap is now 93600 seconds. A LimitRange showed a change on every plan; its defaults are now
stated.

**Desktop.** The smoke test refused to start while someone was connected, because EDH's DCV agent counted as a GPU
process. The verify step now ignores the DCV agent.

**Newcomer test.** `pai edh doctor` failed a fresh computer that had no settings for EDH's EKS cluster. It now warns
instead and says how to get the settings.

## Offline checks

Offline checks are pre-checks: they never replace a live run. They use sanitized EDH 26.11.0 answers, AWS fakes
checked against the botocore models, and a local TLS stand-in.

`pytest tests` covers the `pai edh` commands, the desktop documents, the catalog, the run recorder, the ownership
boundary, the hygiene rules, and `shellcheck` when it is installed. On 2026-12-21, 2325 tests passed and 35 were
skipped on macOS. Of the skipped tests, 1 needs Linux and 34 need a local Kubernetes API server
(`PAI_EDH_KUBE_ASSETS`). Two more tests call Terraform, so pytest skips them when Terraform is not installed.

`terraform fmt` and `terraform validate` pass for every changed root, and `foundation/infra` validates (recorded
2026-12-21). `terraform test` uses mocked providers. Its recorded results from 2026-12-21:

- `edh-on-aws/infra`: 72 pass. Render the example documents first, with
  `python3 -I edh-on-aws/desktop/render.py --example`.
- `edh-on-aws/operator`: 10 pass.
- `edh-on-aws/eks`: 11 pass.
- `edh-on-aws/modules/eks-front-door`: 27 runs, of which 26 have a recorded pass and 1 has no recorded result yet.
- `edh-on-aws/modules/eks-front-door/job-shape`: 4 pass.
- `edh-on-aws/modules/catalog-iam`: 5 pass.
- `isaac-lab-on-aws/infra` and `isaac-gr00t-on-aws/infra`: 3 pass each.
- `cosmos-on-aws/infra`: 20 pass.

## Not run yet

No live run is recorded for these:

- **Setup:** the runbook steps in the EDH portal and in the account, `pai edh admin bundle verify --aws`,
  `pai edh admin bundle render` (the apply wrote the runbook files itself) and `pai edh admin tls-pin --from-acm`.
  Also every use of `pai edh init` other than `--refresh`, a separate network for the PAI Toolchain connected by
  peering, its own desktop stacks (`pai edh admin stack`), and installs limited to each user's own desktops
  (`desktop_owner_principal_tag`).
- **Sign-in and users:** creating a token on the portal page My API Tokens, `pai edh admin user add`, `remove` and
  `reset-password`, and the newcomer test's `--live` option, which also submits `gpu-check` for real.
- **Desktops:** `pai edh desktop create`, `start`, `resize` and `connect`, the availability options workday hold,
  on-demand and reserved with their schedules, the capacity fallback, sharing (`pai edh share`), containers with GPUs
  (`enable_desktop_containers`), image bakes, and one copy of the pai CLI in `/apps` that every desktop shares
  (`pai edh env sync`).
- **Desktop software:** add-ons, `--cancel`, `--logs`, and an install refused on another user's desktop.
- **Training and runs:** pipelines (`g1-velocity-train-eval`, `gr00t-n17-g1-train-eval`), local runs (`--local`),
  the full GR00T fine-tune, offline model archives, `pai edh runs keep` and `rerun`, `@last` in place of a run id,
  plan files (`--from-plan`), and a launch from the EDH portal.
- **EDH Catalog jobs:** the jobs that are off by default, `gr00t-n16-finetune`, `gr00t-n17-finetune-4gpu` and
  `arena-g1-dex3-eval`; the last is not available yet, because its image needs a change to its evaluation script.
  Also the overlay example `isaac-lab-ppo-anymal`, locking a new image for a team job (the UR10 job reuses the Isaac
  Lab image), the lock check for CI (`compile --check`), `edh.catalog.lock` in `config.json`, and team jobs on EKS.
- **EKS:** a private-only API endpoint.
- **Cosmos:** <!-- cosmos-status --> the overlay example `cosmos3-super-generate`, local runs, and a second clip on a
  warm node.
- **Access:** refusing a user outside the Batch user list, the list of EDH users who may see the PAI Toolchain's
  Batch jobs.
- **Operations:** the tasks on the [operations page](operations.md): a new portal certificate, a move from one
  release to the next (each of its commands ran during the setup), a policy revision swap, a desktop image rollover,
  reservation end dates, budget alerts, removing a component, the EDH blue/green upgrade and removing the PAI
  Toolchain.

OSMO is not connected to EDH; it stays a separate component.

## Check a new deployment yourself

Run these checks on your own deployment, in this order. When one fails, `pai edh doctor` prints a fix for each failing
check, and [troubleshooting](../troubleshooting.md) covers the rest.

1. Check that the setup is complete. Both commands exit 0. The doctor ran in the live test; the runbook check did
   not.

   ```bash
   pai edh doctor --aws
   pai edh admin bundle verify --aws
   ```

2. Check that a fresh computer can start. The newcomer test exits 0 when it passes, as it did in the live test.

   ```bash
   edh-on-aws/tests/newcomer/run.sh
   ```

3. Check that your desktop gets the software. The install passes, a re-run skips the finished stages, and the smoke
   test passes, as in the live test.

   ```bash
   pai edh desktop install <desktop>
   pai edh desktop install <desktop> --smoke --accept-eula
   ```

4. Try the desktop options you use: the availability options, stop and start, the capacity fallback, reserved
   desktops and containers with GPUs. None of these ran in the live test.

5. Run a first job. It exits 0 when the job succeeds. In the live test, it took about 10 minutes and cost under $1.

   ```bash
   pai edh run gpu-check --watch
   ```

6. Run each deployed EDH Catalog job once. One smoke run per job succeeds, `pai edh runs show <run id>` names you as
   the owner, and `pai edh runs artifacts <run id>` lists the outputs. This held for the jobs above.

   ```bash
   pai edh runs show <run id>
   pai edh runs artifacts <run id>
   ```

7. Check that your EKS cluster takes jobs. `pai edh eks clusters` says ready, and the job exits 0, as in the live
   test.

   ```bash
   pai edh eks clusters
   pai edh run gpu-check --backend eks --watch
   ```

8. Check that outsiders are refused: a user outside the Batch user list cannot see or submit the PAI Toolchain's
   jobs. This check did not run in the live test.

Write down the results without environment values: the EDH release, the date, and pass or fail for each check. Leave
out account ids, names, addresses and run ids.
