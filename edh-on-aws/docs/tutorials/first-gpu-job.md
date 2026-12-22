# Run your first GPU job through EDH

Status (2026-12-21): [tested live](../../README.md#validation-status) on AWS Batch, Amazon EKS and the GR00T compute.

## What you get

A one-GPU check that proves the whole path, from your EDH sign-in to a GPU in the cloud. In the live test it waited
about 1 minute for a GPU, pulled its image in 7.5 to 8.5 minutes, ran for seconds and cost less than $1.

EDH (Engineering Development Hub) is the portal in your AWS account that runs your jobs and gives you GPU desktops.
The job is the catalog entry `gpu-check`, a ready-made job. Prices are estimates from On-Demand list prices, before
discounts, storage and data transfer.

## Before you start

- You can sign in: see [Start here](../../README.md#start-here) in the README.
- Optional: AWS credentials on this computer. Your EDH sign-in is enough to run and follow the job; AWS credentials
  add the `result` line, the logs and the output files
  ([what needs which](../../README.md#what-works-with-only-your-edh-sign-in)).

## Run the check on AWS Batch

AWS Batch queues your job and starts a GPU for it.

1. List what you can run.

   ```bash
   pai edh catalog   # tested live
   ```

   `gpu-check` shows `ready` in the BATCH column (abridged output):

   ```text
   ENTRY                   CATEGORY    BATCH         EKS           SMOKE COST  MATURITY
   gpu-check               check       ready         not deployed  ~$0.85      preview
   ```

2. Preview the job. A dry run sends nothing.

   ```bash
   pai edh run gpu-check --dry-run   # tested live
   ```

   It prints the plan with its cost, then the exact request to EDH.

3. Run the job and follow it to the end.

   ```bash
   pai edh run gpu-check --watch   # tested live
   ```

   It prints the plan again and asks `Submit this run?`. Answer `y`. The next line is your run id, the run's name:

   ```text
   gpu-check-<yymmdd>-<hhmmss>-<4 hex>
   <time> SUBMITTED
   <time> RUNNABLE   waiting for capacity
   <time> STARTING   pulling the image            waited <wait> for capacity
   <time> RUNNING    running                      pulled in <pull>
   <time> SUCCEEDED  exit 0                       ran <runtime> · ~$<cost>
   result   GPU NVIDIA L40S, CUDA 12.8
   outputs  s3://<outputs bucket>/edh-runs/gpu-check/<run id>/  (expires <date>)
   ```

   The command exits with code 0 when the job succeeds. The `result` line names the GPU that the job got.

4. Read the run record: what `pai` saved about this run.

   ```bash
   pai edh runs show <run id>   # tested live
   ```

   It prints the state `succeeded`, you as the owner, the runtime and a cost estimate. Without AWS credentials it
   warns that it cannot read the run records, which is expected.

## Run it on Amazon EKS instead

Amazon EKS is the managed Kubernetes service of AWS. Use it only when your cluster is connected to EDH and your
computer has the team's EKS settings ([Run jobs on your Amazon EKS cluster](../run-on-eks.md)):

```bash
pai edh eks clusters                          # tested live
pai edh run gpu-check --backend eks --watch   # tested live
```

`eks clusters` lists your cluster as `ready`. In the live test the GPU node pool started from zero, so the job
waited 13 min 36 s. It ended like this, priced for the node only:

```text
<time> SUCCEEDED  exit 0                       ran 3s · ~$0.75
result   GPU NVIDIA L40S, CUDA 12.8
outputs  s3://<outputs bucket>/edh-runs/gpu-check/<run id>/  (expires <date>)
```

## Check the GR00T compute

Run this when your setup has the GR00T component, for example for the [UR3 arm example](../example-ur3-arm.md).

```bash
pai edh run gpu-check-gr00t --watch   # tested live
```

It runs the same check on the GR00T job queue and image, and got an NVIDIA L40S in the live test.

## See it in the EDH portal

EDH shows you only your own jobs, with you as their owner.

- AWS Batch: open `<portal URL>/containers/batch/list` (AWS Batch Containers > My Batch Jobs), and widen the time
  range if needed. Info on a job shows its status, exit code and log stream.
- EKS: open `<portal URL>/containers/eks/list?namespace=edh-jobs`. Without `?namespace=edh-jobs` the list looks empty.

<!-- screenshot: 04-portal-batch-jobs.png -->
> **Screenshot to come:** The EDH portal's AWS Batch jobs list, with your `gpu-check` job marked Succeeded.

<!-- screenshot: 05-portal-batch-job-detail.png -->
> **Screenshot to come:** One Batch job opened with Info: its status, owner, exit code and log stream.

<!-- screenshot: 06-portal-eks-jobs.png -->
> **Screenshot to come:** The EDH portal's EKS jobs list at `?namespace=edh-jobs`, with a Succeeded `gpu-check` job.

## Change the job

`gpu-check` has no settings of its own. These options work for every entry:

| To | Add |
|---|---|
| Skip the question before it submits | `--yes` |
| Choose where it runs | `--backend batch` or `--backend eks` |
| Stop following after a while (the job continues) | `--watch-timeout 20m` |
| Set a shorter time limit | `--max-runtime 10m` (default 15m, limit 30m) |

`pai edh run gpu-check --help` lists every option.

## If something goes wrong

| You see | Do this |
|---|---|
| `gpu-check is not ready on any backend` | The message gives the reason and the fix: [Deploy an entry](../training-jobs.md#deploy-an-entry) |
| `RUNNABLE` for a long time, then a `hint` about capacity | No free GPU of that type, or the compute environment is at its limit. The job keeps waiting; Ctrl-C stops only the watching |
| No `result` line | Expected without AWS credentials: `SUCCEEDED` and exit 0 show that it worked |
| `confirmation needed: run interactively or pass --yes` | You ran it from a script: add `--yes` |
| `gpu-check is not-deployed on eks` | Your computer lacks the team's EKS settings: [get them](../run-on-eks.md#get-the-teams-eks-settings) |

More fixes: [Training job problems](../troubleshooting.md#training-job-problems).

## Next

- [Train a G1 humanoid robot to walk](train-g1-walking.md)
- [Train a UR10 robot arm to reach targets](train-ur10-reach.md)
- [All tutorials](README.md)
