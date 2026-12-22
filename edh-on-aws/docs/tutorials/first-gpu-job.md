# Run your first GPU job through EDH

The EDH Catalog job `gpu-check` asks EDH for one GPU, reports which GPU and CUDA version it got, and ends. It proves
the whole path from your EDH sign-in to a GPU in the cloud. On AWS Batch it waits about a minute for a GPU, pulls its
image in 7.5 to 8.5 minutes, runs for seconds and costs less than $1, estimated from On-Demand list prices before
discounts, storage and data transfer.

You need:

- The `pai` CLI, installed and signed in as in the [Quickstart](../../README.md#quickstart).
- Optionally, AWS credentials on this computer. Your EDH sign-in is enough to run and follow the job. AWS credentials
  add the `result` line, the logs and the output files.

## 1. Check that the job is ready

`pai edh catalog` lists the EDH Catalog jobs, the backends each one is ready on, and the cost of a smoke run.

```bash
pai edh catalog
```

`gpu-check` shows `ready` in the BATCH column:

```text
ENTRY                   CATEGORY    BATCH         EKS           SMOKE COST  MATURITY
gpu-check               check       ready         not deployed  ~$0.85      preview
```

## 2. Check the plan and its cost

A dry run prints the plan with its cost, then the exact request to EDH. It sends nothing.

```bash
pai edh run gpu-check --dry-run
```

## 3. Run the job and follow it

Without `--dry-run`, the command prints the plan again and asks `Submit this run?`. Answer `y`. With `--watch`, `pai`
then follows the job through SUBMITTED, RUNNABLE (waiting for a GPU), STARTING (pulling the image) and RUNNING.

```bash
pai edh run gpu-check --watch
```

The first line it prints is your run id, the run's name, in the form `gpu-check-<yymmdd>-<hhmmss>-<4 hex>`. Later
commands call it `<run id>`. The run ends with:

```text
<time> SUCCEEDED  exit 0                       ran <runtime> · ~$<cost>
result   GPU NVIDIA L40S, CUDA 12.8
outputs  s3://<outputs bucket>/edh-runs/gpu-check/<run id>/  (expires <date>)
```

The command exits with code 0 when the job succeeds, and the `result` line names the GPU that the job got.

## 4. Read the run record

The run record is what `pai` saved about the run.

```bash
pai edh runs show <run id>
```

It prints the state `succeeded`, you as the owner, the runtime and a cost estimate. Without AWS credentials it warns
that it cannot read the run records, which is expected.

## 5. Find the job in the EDH portal

EDH shows you only your own jobs, with you as their owner. Open `<portal URL>/containers/batch/list`, which is AWS
Batch Containers > My Batch Jobs, and widen the time range if needed. Info on a job shows its status, exit code and
log stream.

<!-- screenshot: 04-portal-batch-jobs.png -->

*Screenshot to come: the EDH portal's AWS Batch jobs list, with your `gpu-check` job marked Succeeded.*

<!-- screenshot: 05-portal-batch-job-detail.png -->

*Screenshot to come: one Batch job opened with Info, showing its status, owner, exit code and log stream.*

## Run the check on Amazon EKS

Use this when your team's EKS cluster is connected to EDH and your computer has the team's EKS settings, as described
in [Run jobs on your Amazon EKS cluster](../run-on-eks.md).

1. List the EKS clusters that EDH knows. Yours shows `ready`.

   ```bash
   pai edh eks clusters
   ```

2. Run the check on EKS:

   ```bash
   pai edh run gpu-check --backend eks --watch
   ```

   When the GPU node pool starts from zero, the job first waits for a node, 13 min 36 s in the measured run. The run
   ends like this, priced for the node only:

   ```text
   <time> SUCCEEDED  exit 0                       ran 3s · ~$0.75
   result   GPU NVIDIA L40S, CUDA 12.8
   outputs  s3://<outputs bucket>/edh-runs/gpu-check/<run id>/  (expires <date>)
   ```

3. In the EDH portal, EKS jobs are at `<portal URL>/containers/eks/list?namespace=edh-jobs`. Without
   `?namespace=edh-jobs` the list looks empty.

   <!-- screenshot: 06-portal-eks-jobs.png -->

   *Screenshot to come: the EDH portal's EKS jobs list at `?namespace=edh-jobs`, with a Succeeded `gpu-check` job.*

## Check the GR00T compute

If your setup includes the GR00T component, for example for the [UR3 arm example](../example-ur3-arm.md),
`gpu-check-gr00t` runs the same check on the GR00T job queue and image.

```bash
pai edh run gpu-check-gr00t --watch
```

## Change the settings

`gpu-check` has no settings of its own, but these options work for every EDH Catalog job. `--yes` skips the question
before it submits, and `--backend batch` or `--backend eks` chooses where the job runs. `--watch-timeout 20m` stops
following after a while, and the job continues. `--max-runtime 10m` sets a shorter time limit: the default is 15
minutes and the limit 30. `pai edh run gpu-check --help` lists every option.

## If something goes wrong

- `gpu-check is not ready on any backend`: the message gives the reason and the fix. Deploying a job is described in
  [Training jobs](../training-jobs.md#deploy-an-entry).
- `RUNNABLE` for a long time, then a `hint` about capacity: no GPU of that type is free, or the compute environment
  is at its limit. The job keeps waiting, and Ctrl-C stops only the watching.
- No `result` line: expected without AWS credentials. `SUCCEEDED` and exit 0 show that the job worked.
- `confirmation needed: run interactively or pass --yes`: you ran the command from a script, so add `--yes`.
- `gpu-check is not-deployed on eks`: your computer lacks the team's EKS settings.
  [Get them](../run-on-eks.md#get-the-teams-eks-settings).

More fixes are in [Training job problems](../troubleshooting.md#training-job-problems).
