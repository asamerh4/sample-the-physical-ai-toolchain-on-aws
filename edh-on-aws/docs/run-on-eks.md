# Run jobs on your Amazon EKS cluster (optional)

Status (2026-12-21): partly tested live ([validation status](../README.md#validation-status)). Tested once, with
`gpu-check` on a Kubernetes 1.37 cluster built with `cosmos-on-aws/infra`.

## What you get

You run catalog entries on your own PAI Amazon EKS cluster through EDH, with only your EDH sign-in. In the live
test, `gpu-check` waited about 13 minutes for a GPU node, ran for 3 s and cost about $0.75 (an estimate of the node
price).

## When to use EKS instead of AWS Batch

AWS Batch is the default, and it is tested more. Use EKS when you already run a PAI EKS cluster, such as the one
from the [Cosmos EKS guide](../../cosmos-on-aws/eks-deployment-guide.md), and want EDH jobs on it.

The connection between EDH and your cluster is narrow; the CLI calls it the EKS front door. EDH may start jobs only
in the namespace `edh-jobs`, a separate area of the cluster. Each job gets the shape of a job profile: the image,
GPU count and limits of one catalog entry.

OSMO is not connected to EDH; it stays a separate component.

## Before you start

- You can sign in: [README Start here](../README.md#start-here).
- Your cluster is connected: [Connect your EKS cluster (once)](#connect-your-eks-cluster-once).
- Your computer has the team's EKS settings: [Get the team's EKS settings](#get-the-teams-eks-settings).

## Run a job on EKS

1. Check that EDH sees your cluster.

   ```bash
   pai edh eks clusters    # tested live
   ```

   Your cluster shows the status `ready`, the namespace `edh-jobs` and its job profiles, such as `gpu-check`. The
   status `not-approved` means that your computer lacks the team's EKS settings.

2. Run the GPU check on EKS.

   ```bash
   pai edh run gpu-check --backend eks --watch    # tested live
   ```

   pai asks before it submits. Its cost line says "node price only": it counts the GPU node, not the cluster.

   In the live test, the EDH GPU node pool scaled up from zero in about 13 minutes, and the job ran for 3 s. EDH
   recorded the signed-in user as the job's owner. With AWS credentials, pai also prints the result:
   `GPU NVIDIA L40S, CUDA 12.8`.

3. See the job in the EDH portal. Open `<portal URL>/containers/eks/list?namespace=edh-jobs`. Without
   `?namespace=edh-jobs`, the list looks empty.

<!-- screenshot: 06-portal-eks-jobs.png -->
> **Screenshot to come:** The EDH portal's EKS jobs list at `?namespace=edh-jobs`, with your `gpu-check` job Succeeded.

EKS runs send no logs to Amazon CloudWatch yet, and pipelines cannot use EKS steps yet.

## Get the team's EKS settings

`--backend eks` needs the team's EKS settings on your computer: the `edh.eks` block of `config.json`. Without them,
`pai edh doctor` warns that your settings name no EKS front door, and runs use AWS Batch only. Write the settings
once, in your clone, with your AWS credentials:

```bash
pai edh init --cluster-id <cluster id> --tls-pin-sha256 <sha256> --refresh    # not tested live
```

It reads what you deployed and writes the non-secret team settings into `config.json`. Check the result with
`pai edh eks clusters`: your cluster reads `ready`.

Leave out `--tls-pin-sha256` when the portal has a publicly trusted certificate. Add `--pai-project <project_name>`
when your `project_name` is not `physical-ai`.

`pai edh init --refresh` ran live once, but its exact options are not recorded. Run it again after each change of
the deployment. All options are in
[Settings and choices](reference/configuration.md#write-the-team-settings-once-pai-edh-init-not-tested-live).

A teammate without AWS credentials can use your `config.json` instead. Commit it only to your team's private fork,
never to a public repository.

## Connect your EKS cluster (once)

You connect a cluster once, with admin rights on the AWS account and on the cluster. It takes four Terraform
applies; the first, `edh-on-aws/infra`, is part of the one-time setup. All four ran live on 2026-12-21.

First check that the cluster runs Kubernetes 1.36 or later, with its private API endpoint on. A public API endpoint
may stay on only for listed address ranges, never `0.0.0.0/0` or `::/0`. Terraform, Helm and `kubectl` must reach
the API: from inside the VPC, or through the public endpoint from your own address range.

For the Cosmos cluster, set these variables of `cosmos-on-aws/infra` in a file outside the repository, because the
file names your account's resources. Below, `<your var file>` is its absolute path.

| Variable | Set it to |
|---|---|
| `eks_endpoint_public_access_cidrs` | `[]` to keep the API private, then run Terraform inside the VPC; or your administrators' address ranges |
| `eks_kubernetes_version` | `"1.36"` or later; the default is `"1.37"`. EKS steps up one minor version per apply: 1.31 to 1.37 takes six |
| `eks_edh_node_groups` | The EDH GPU pool, for example `{ gpu = { instance_types = ["g6e.4xlarge"], max_size = 2 } }`. Keep the name `gpu`, which most built-in entries ask for; `max_size` caps the cost |
| `eks_cluster_api_ingress_security_group_ids` | Append EDH's controller security group, so EDH reaches the API. Its id is in the SSM parameter `/<project_name>/edh/controller-sg-id` |
| `eks_admin_principal_arns` | The role that runs Terraform; this root gives the cluster's creator no access, so the apply fails without it |
| `edh_cluster_ids` | `[]` for now |

The EDH GPU pool starts at zero nodes and scales up when a job needs a GPU.

## Apply the connection in order

> **Warning:** Put the values of your first Cosmos apply into the same file, such as `aws_region` and
> `enable_eks_cluster = true`. Without `enable_eks_cluster = true`, the plan deletes the cluster.

1. Apply the cluster's root with these variables.

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<your var file>    # tested live
   ```

   The cluster gets the EDH GPU pool and the add-ons that EDH jobs need. EDH does not see the cluster yet.

2. Connect EDH. Copy `edh-on-aws/eks/terraform.tfvars.example` to `<cluster>.tfvars` in the same folder; Git
   ignores it. Set `aws_region` and `cluster_name`, for Cosmos `<project_name>-<environment>-cosmos3`.

   Also set `project_name` and `environment` when yours are not `physical-ai` and `dev`. Delete the example's
   `profiles` block, because the catalog provides the profiles.

   ```bash
   # tested live
   terraform -chdir=edh-on-aws/eks init
   terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles > /tmp/profiles.json
   terraform -chdir=edh-on-aws/eks apply -var-file=<cluster>.tfvars -var "catalog_profiles_json=$(cat /tmp/profiles.json)"
   ```

   It creates the namespace `edh-jobs`, EDH's access to it, the job role and the admission policies that check every
   job. Then it records the connection as ready.

3. Let EDH see the cluster: set `edh_cluster_ids = ["<cluster id>"]`, with your EDH cluster id, and apply the
   cluster's root again.

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<your var file>    # tested live
   ```

   The plan refuses this until step 2 has recorded the connection as ready. Then the cluster appears on the Amazon
   EKS Containers page of the EDH portal.

Now [get the team's EKS settings](#get-the-teams-eks-settings) and run `pai edh eks clusters`. With AWS
credentials, `pai edh doctor --aws` also checks the cluster: its version, its API endpoints and EDH's access.

## Use the low-level EKS commands (not tested live)

`pai edh run <entry> --backend eks` is the everyday way. These commands act on EKS jobs by their job name:

```bash
pai edh eks submit --entry gpu-check --dry-run    # not tested live
pai edh eks list    # not tested live
pai edh eks show <name>    # not tested live
pai edh eks logs <name> --follow    # not tested live
pai edh eks cancel <name>    # not tested live
pai edh eks images    # not tested live
```

`submit --dry-run` prints the exact form and sends nothing. EKS jobs send no logs to CloudWatch yet. Read them with
`kubectl logs` through a viewer access entry (`viewer_principal_arns` in `edh-on-aws/eks`), or from the run records
with `pai edh runs logs <run id>`.

## Start an EKS job from the EDH portal (not tested live)

In the EDH portal, open Amazon EKS Containers and fill in the job form:

- Image: the tag that `pai edh eks images` lists for the entry's profile.
- Namespace: `edh-jobs`.
- Job name: 1 to 51 characters, lowercase letters, digits and `-`.
- GPUs: the profile's exact count. The form's default of 0 is refused.
- CPUs and memory: keep the form's defaults of 1 and 1 GB to get the profile's shape.
- Environment values: only the profile's settings, and never a secret, because EDH logs them.

The admission policies complete or refuse the job, and a refusal names what to change. The portal's image list
shows PAI's repositories only when the Foundation sets `edh_cluster_ids` (`foundation/infra`).

## Stop EKS jobs quickly, or remove the connection (not tested live)

- To stop new EDH jobs from getting a GPU on the cluster, set `quota = { gpus = 0 }` in `<cluster>.tfvars`. Then
  apply `edh-on-aws/eks` again as in step 2. This is the kill switch.
- To remove the connection, go in reverse order. First apply the cluster's root with `edh_cluster_ids = []`, so EDH
  no longer sees the cluster. Then run `terraform destroy` in `edh-on-aws/eks` with the same variable file.

## Cosmos video generation

<!-- cosmos-status -->
Cosmos 3 Nano ran live through EDH on 2026-12-22: [Generate a robot video with Cosmos](tutorials/generate-a-video-with-cosmos.md).
The entry `cosmos3-nano-generate` is off by default. Turning it on is a one-time setup: build its job image, stage the
model weights in Amazon S3 once, and set three adoption values
([the Cosmos job guide](../catalog/images/cosmos3-job/README.md)). The entry has no AWS Batch backend: it runs on
EKS or locally. The example team entry `cosmos3-super-generate` (8 GPUs) is not tested live.

Each EDH job starts from scratch: it restores the 54 GB weights archive and loads the model, so a clip takes about
30 minutes once the GPU is there. For live demos, keep a server running instead (next section).

## Keep a Cosmos server running for live demos

Status: tested live once, 2026-12-22. This path is for admins with `kubectl` access to the cluster, not for EDH users.

PAI's own Cosmos chart (`cosmos-on-aws/charts/cosmos3`) runs a Cosmos 3 Nano server that keeps the model loaded. The
files in `edh-on-aws/eks/cosmos-service/` put it on the EDH GPU pool, in its own namespace `cosmos`: a values file,
and a network policy that lets no pod in the cluster reach the server. You reach it through `kubectl port-forward`,
which listens on your computer's 127.0.0.1 only.

1. Create the namespace, its service account and network policy, and the Hugging Face token Secret. The token goes
   from Secrets Manager straight into the cluster and is never printed:

   ```bash
   kubectl create namespace cosmos
   kubectl -n cosmos create serviceaccount cosmos3
   kubectl apply -f edh-on-aws/eks/cosmos-service/networkpolicy.yaml
   aws secretsmanager get-secret-value --secret-id <hf-token secret> --query SecretString --output text \
     | kubectl -n cosmos create secret generic hf-token --from-file=token=/dev/stdin
   ```

2. Install the chart with the values file. Use the copy of the vLLM-Omni base image that the Cosmos job build put in
   your ECR, by digest (`BASE_PLATFORM_DIGEST` in `edh-on-aws/catalog/images/cosmos3-job/versions.env`):

   ```bash
   helm upgrade --install cosmos3 cosmos-on-aws/charts/cosmos3 -n cosmos \
     -f edh-on-aws/eks/cosmos-service/values-edh-pool.yaml \
     --set-string aws.region=<region> \
     --set-string image.ref=<account>.dkr.ecr.<region>.amazonaws.com/<project>/cosmos3@<base platform digest>
   ```

   The chart accepts only the weights archive that PAI validated, so this server downloads Cosmos 3 Nano and its
   guardrails from Hugging Face when it starts. In the live test it was ready about 9 minutes after the pod started.

3. Forward the port and open the server's interactive API page at `http://127.0.0.1:18000/docs`:

   ```bash
   kubectl -n cosmos port-forward svc/cosmos3 18000:8000 --address 127.0.0.1
   ```

   Generate with `POST /v1/videos` (the same request as the catalog job), poll `GET /v1/videos/<id>`, and play
   `GET /v1/videos/<id>/content`. The server holds one GPU node of the pool while it runs; EDH jobs use the pool's
   other node. Stop it with `helm uninstall cosmos3 -n cosmos`.

## Hold GPU capacity (optional)

GPU capacity can run out in a Region: on 2026-12-22 no g6e.4xlarge was free in any zone of us-west-2 for half an
hour. Two settings and one reservation help:

- List several single-GPU instance types for the pool, in order of preference, for example
  `eks_edh_node_groups = { gpu = { instance_types = ["g6e.8xlarge", "g6e.4xlarge", "g7e.4xlarge"], max_size = 2 } }`
  in the settings of `cosmos-on-aws/infra`. Every type needs at least 44 GB of GPU memory for Cosmos 3 Nano, and the
  smallest type must fit the profiles' CPU and memory.
- Create an open On-Demand Capacity Reservation when a GPU is free. It is billed whether it is used or not, and any
  matching launch in that zone uses it, also AWS Batch:

  ```bash
  aws ec2 create-capacity-reservation --instance-type g6e.8xlarge --instance-platform Linux/UNIX \
    --availability-zone <zone> --instance-count 1 --instance-match-criteria open \
    --end-date-type limited --end-date <date>T00:00:00Z
  ```

- Pin the pool to that zone with `subnet_ids = ["<private subnet in that zone>"]` in the same pool settings, so its
  nodes land in the reservation. Changing the instance types or subnets replaces the pool's node group: apply it when
  no job runs.

## If something goes wrong

| You see | Do this |
|---|---|
| `not-approved` in `pai edh eks clusters`, or a doctor warning that your settings name no EKS front door | Your computer lacks the team's EKS settings: [get them](#get-the-teams-eks-settings) |
| `pai edh doctor --aws` fails the cluster check (`eks.cluster:<name>`) | Fix the cluster's root (`eks_kubernetes_version`, `eks_endpoint_public_access_cidrs`), then apply `edh-on-aws/eks` again |
| The job stays `Pending` | The EDH GPU pool scales from zero: about 13 minutes in the live test. After 10 minutes the watch prints a hint |
| EDH refuses a job | The message names what to change, such as the GPU count, the image or an environment name |
| The portal's EKS job list is empty | Add `?namespace=edh-jobs` to its address |

For more problems and fixes, see [Fix a problem](troubleshooting.md#amazon-eks-problems).

## Next

- [Train and evaluate on AWS with your EDH sign-in](training-jobs.md)
- [The EKS connection's limits](reference/security.md#the-eks-connections-limits)
- [Fix a problem](troubleshooting.md#amazon-eks-problems)
