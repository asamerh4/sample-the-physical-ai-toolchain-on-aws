# Jobs on Amazon EKS

EDH can also submit [EDH Catalog jobs](training-jobs.md) to an Amazon EKS cluster of the PAI Toolchain, such as the
cluster from the [Cosmos EKS guide](../../cosmos-on-aws/eks-deployment-guide.md). Engineers still need only their EDH
sign-in. AWS Batch remains the default and the more tested backend. EKS is for teams that already run a PAI Toolchain
EKS cluster and want EDH jobs on it.

The connection between EDH and the cluster is narrow, and the CLI calls it the EKS front door. EDH may start jobs only
in the namespace `edh-jobs`, and each job gets the shape of a job profile: the image, GPU count and limits of one EDH
Catalog job. The [security reference](reference/security.md#the-eks-connections-limits) lists all of the connection's
limits. OSMO is not connected to EDH and stays a separate component.

Prerequisites:

- the pai CLI, signed in to EDH as in the [Quickstart](../README.md#quickstart);
- a cluster that an administrator has connected, as in
  [Connect your EKS cluster once](#connect-your-eks-cluster-once);
- the team's EKS settings on your computer, as in [Get the team's EKS settings](#get-the-teams-eks-settings);
- for administrators: Terraform, `kubectl`, Helm, and AWS credentials with admin rights on the account and on the
  cluster.

Commands on this page use the default project name `physical-ai` and environment `dev`. Replace them where yours
differ.

## Run a job on EKS

These steps run `gpu-check` on the cluster's EDH GPU pool. The pool starts at zero nodes and scales up when a job
needs a GPU.

1. Check that EDH sees your cluster:

   ```bash
   pai edh eks clusters
   ```

   Your cluster shows the status `ready`, the namespace `edh-jobs` and its job profiles, such as `gpu-check`. The
   status `not-approved` means that your computer lacks [the team's EKS settings](#get-the-teams-eks-settings).

2. Run the GPU check on EKS. pai asks before it submits. Its cost line says "node price only", because it counts the
   GPU node, not the cluster.

   ```bash
   pai edh run gpu-check --backend eks --watch
   ```

   The job can wait about 13 minutes while the pool scales up from zero, then runs for 3 seconds. The run costs
   about $0.75, an estimate of the node price. EDH records you as the job's owner, and with AWS credentials pai also
   prints the result, `GPU NVIDIA L40S, CUDA 12.8`.

3. See the job in the EDH portal at `<portal URL>/containers/eks/list?namespace=edh-jobs`. Without
   `?namespace=edh-jobs`, the list looks empty.

   <!-- screenshot: 06-portal-eks-jobs.png -->

   *Screenshot to come: the EDH portal's EKS jobs list at `?namespace=edh-jobs`, with your `gpu-check` job Succeeded.*

EKS runs send no logs to Amazon CloudWatch yet. Read them from the run record with `pai edh runs logs <run id>`, or
with `kubectl logs` through a viewer access entry (`viewer_principal_arns` in `edh-on-aws/eks`). Pipelines cannot use
EKS steps yet.

## Get the team's EKS settings

`--backend eks` needs the team's EKS settings on your computer: the `edh.eks` block of `config.json`. Without them,
`pai edh doctor` warns that your settings name no EKS front door, and runs use AWS Batch only. You write them once,
in your clone, with your AWS credentials.

1. Write the settings. The command reads what you deployed and writes the non-secret team settings into
   `config.json`:

   ```bash
   pai edh init --cluster-id <cluster id> \
     --tls-pin-sha256 <sha256> \
     --refresh
   ```

   `<sha256>` is the portal's certificate pin from
   [step 2 of the one-time setup](one-time-setup.md#2-get-the-portal-certificate-pin). Leave out `--tls-pin-sha256`
   when the portal has a publicly trusted certificate. Add `--pai-project <project name>` when your `project_name` is
   not `physical-ai`.

2. Check the result. Your cluster reads `ready`:

   ```bash
   pai edh eks clusters
   ```

Run `pai edh init --refresh` again after each change of the deployment. Its exact options have not been confirmed in a
live run. All options are in
[Settings and choices](reference/configuration.md#write-the-team-settings-once).

A teammate without AWS credentials can use your `config.json` instead. Commit it only to your team's private fork,
never to a public repository.

## Connect your EKS cluster once

An administrator connects a cluster once, with admin rights on the AWS account and on the cluster. It takes four
Terraform applies. The first, `edh-on-aws/infra`, is part of the [one-time setup](one-time-setup.md), and the steps
below add the other three, for the Cosmos cluster of `cosmos-on-aws/infra`.

The cluster must run Kubernetes 1.36 or later, with its private API endpoint on. A public API endpoint may stay on
only for listed address ranges, never `0.0.0.0/0` or `::/0`. Terraform, Helm and `kubectl` must reach the API, from
inside the VPC or through the public endpoint from your own address range.

### 1. Add the EDH GPU pool to the cluster

The cluster's root gets a GPU node pool for EDH jobs and the add-ons that EDH jobs need. EDH does not see the cluster
yet.

1. Create a variable file outside the repository, because it names your account's resources. Below, `<var file>` is
   its absolute path. Set:

   ```hcl
   aws_region                                 = "<region>"
   enable_eks_cluster                         = true
   eks_kubernetes_version                     = "1.37"
   eks_endpoint_public_access_cidrs           = ["<admin address range>"]
   eks_cluster_api_ingress_security_group_ids = ["<EDH controller security group id>"]
   eks_admin_principal_arns                   = ["<ARN of the role that runs Terraform>"]
   eks_edh_node_groups                        = { gpu = { instance_types = ["g6e.4xlarge"], max_size = 2 } }
   edh_cluster_ids                            = []
   ```

   Without `enable_eks_cluster = true`, the plan deletes the cluster, so keep it and the other values of your first
   Cosmos apply in this file.

   Most built-in EDH Catalog jobs ask for the pool name `gpu`, and `max_size` caps the cost. The default Kubernetes
   version is 1.37. EKS steps up one minor version per apply, so 1.31 to 1.37 takes six applies.

   For the public endpoint, list your administrators' address ranges, or set `[]` to keep the API private and run
   Terraform inside the VPC. A private-only endpoint has not run live.

   EDH's controller security group lets EDH reach the API. Its id is in the SSM parameter
   `/physical-ai/edh/controller-sg-id`. If the list already holds security groups, append it at the end. The admin
   ARN is the role that runs Terraform: this root gives the cluster's creator no access, so the apply fails without
   it. `edh_cluster_ids` stays empty until step 3.

2. Apply the cluster's root:

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<var file>
   ```

### 2. Connect EDH to the cluster

This creates the namespace `edh-jobs`, EDH's access to it, the job role and the admission policies that check every
job. It then records the connection as ready.

1. Copy the example settings. Git ignores the copy:

   ```bash
   cp edh-on-aws/eks/terraform.tfvars.example edh-on-aws/eks/physical-ai-dev-cosmos3.tfvars
   ```

2. Edit `edh-on-aws/eks/physical-ai-dev-cosmos3.tfvars` and set the Region and the name of the Cosmos cluster:

   ```hcl
   aws_region   = "<region>"
   cluster_name = "physical-ai-dev-cosmos3"
   ```

   Also set `project_name` and `environment` if yours differ. Delete the example's `profiles` block, because the
   catalog provides the profiles.

3. Initialize the folder and export the catalog's job profiles:

   ```bash
   terraform -chdir=edh-on-aws/eks init
   terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles > /tmp/profiles.json
   ```

4. Apply with those profiles:

   ```bash
   terraform -chdir=edh-on-aws/eks apply \
     -var-file=physical-ai-dev-cosmos3.tfvars \
     -var "catalog_profiles_json=$(cat /tmp/profiles.json)"
   ```

### 3. Let EDH see the cluster

EDH sees the cluster once your EDH cluster id is in the cluster's settings. The plan refuses this until step 2 has
recorded the connection as ready.

1. Edit `<var file>` and set your EDH cluster id:

   ```hcl
   edh_cluster_ids = ["<cluster id>"]
   ```

2. Apply the cluster's root again:

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<var file>
   ```

   The cluster then appears on the Amazon EKS Containers page of the EDH portal.

### 4. Check the connection

Write [the team's EKS settings](#get-the-teams-eks-settings) first, then check that EDH sees the cluster. With AWS
credentials, `pai edh doctor --aws` also checks the cluster's version, its API endpoints and EDH's access:

```bash
pai edh eks clusters
pai edh doctor --aws
```

## Work with EKS jobs by job name

`pai edh run <entry> --backend eks` is the everyday way to run on EKS. The `pai edh eks` commands act on EKS jobs
directly, by their job name. They have not run live yet.

See what a submission would send. The dry run prints the exact form and sends nothing:

```bash
pai edh eks submit --entry gpu-check --dry-run
```

List the EKS jobs, show one, follow its logs or cancel it:

```bash
pai edh eks list
pai edh eks show <job name>
pai edh eks logs <job name> --follow
pai edh eks cancel <job name>
```

List the image tags of the job profiles, which the portal's job form asks for:

```bash
pai edh eks images
```

## Start an EKS job from the EDH portal

In the EDH portal, open Amazon EKS Containers and fill in the job form as follows. This path has not run live yet.

- Image: the tag that `pai edh eks images` lists for the job's profile.
- Namespace: `edh-jobs`.
- Job name: 1 to 51 characters, lowercase letters, digits and `-`.
- GPUs: the profile's exact count. The form's default of 0 is refused.
- CPUs and memory: the form's defaults of 1 and 1 GB, which give the job the profile's shape.
- Environment values: only the profile's settings, and never a secret, because EDH logs them.

The admission policies complete or refuse the job, and a refusal names what to change. The portal's image list shows
the PAI Toolchain's repositories only when the Foundation sets `edh_cluster_ids` in `foundation/infra`.

## Stop new EKS jobs quickly

The kill switch stops new EDH jobs from getting a GPU on the cluster. It has not run live yet.

1. Edit `edh-on-aws/eks/physical-ai-dev-cosmos3.tfvars` and set:

   ```hcl
   quota = { gpus = 0 }
   ```

2. Apply `edh-on-aws/eks` again with the catalog's profiles, as in
   [Connect EDH to the cluster](#2-connect-edh-to-the-cluster).

## Remove the EKS connection

Remove the connection in reverse order: first EDH stops seeing the cluster, then the connection goes. This has not
run live yet.

1. Set `edh_cluster_ids = []` in `<var file>`, then apply the cluster's root:

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<var file>
   ```

2. Destroy the connection with the same variable file as before:

   ```bash
   terraform -chdir=edh-on-aws/eks destroy -var-file=physical-ai-dev-cosmos3.tfvars
   ```

## Generate videos with Cosmos

<!-- cosmos-status -->
Cosmos 3 Nano runs through EDH as the EDH Catalog job `cosmos3-nano-generate`.
[Generate a robot video with Cosmos](tutorials/generate-a-video-with-cosmos.md) walks through a first clip, and the
[validation record](reference/validation.md#amazon-eks) lists its live results. The job has no AWS Batch backend: it
runs on EKS or locally.

The job is off by default. Turning it on is a one-time setup: build its job image, stage the model weights in Amazon
S3 once, and set three adoption values, as described in [the Cosmos job guide](../catalog/images/cosmos3-job/README.md).
The example team job `cosmos3-super-generate` (8 GPUs) has not run live.

Each EDH job starts from scratch: it restores the 54 GB weights archive and loads the model, so a clip takes about 30
minutes once the GPU is there. For live demos, keep a server running instead.

## Keep a Cosmos server running for live demos

The PAI Toolchain's own Cosmos chart (`cosmos-on-aws/charts/cosmos3`) runs a Cosmos 3 Nano server that keeps the
model loaded. The files in `edh-on-aws/eks/cosmos-service/` put it on the EDH GPU pool, in its own namespace `cosmos`:
a values file, and a network policy that lets no pod in the cluster reach the server. You reach it through
`kubectl port-forward`, which listens on your computer's 127.0.0.1 only.

This path is for admins with `kubectl` access to the cluster, not for EDH users.

1. Create the namespace, its service account and its network policy:

   ```bash
   kubectl create namespace cosmos
   kubectl -n cosmos create serviceaccount cosmos3
   kubectl apply -f edh-on-aws/eks/cosmos-service/networkpolicy.yaml
   ```

2. Create the Hugging Face token Secret. The token goes from AWS Secrets Manager straight into the cluster and is
   never printed:

   ```bash
   aws secretsmanager get-secret-value --secret-id <hf-token secret> \
     --query SecretString --output text \
     | kubectl -n cosmos create secret generic hf-token --from-file=token=/dev/stdin
   ```

3. Install the chart with the values file. The image is the copy of the vLLM-Omni base image that the Cosmos job
   build put in your ECR, by digest. `<base platform digest>` is the value of `BASE_PLATFORM_DIGEST` in
   `edh-on-aws/catalog/images/cosmos3-job/versions.env`:

   ```bash
   helm upgrade --install cosmos3 cosmos-on-aws/charts/cosmos3 -n cosmos \
     -f edh-on-aws/eks/cosmos-service/values-edh-pool.yaml \
     --set-string aws.region=<region> \
     --set-string image.ref=<account id>.dkr.ecr.<region>.amazonaws.com/physical-ai/cosmos3@<base platform digest>
   ```

   The chart accepts only one known weights archive, by its checksum, so this server downloads Cosmos 3 Nano and its
   guardrails from Hugging Face when it starts. It is ready about 9 minutes after the pod starts.

4. Forward the port, then open the server's interactive API page at `http://127.0.0.1:18000/docs`:

   ```bash
   kubectl -n cosmos port-forward svc/cosmos3 18000:8000 --address 127.0.0.1
   ```

   Generate a clip with `POST /v1/videos`, the same request as the EDH Catalog job. Poll `GET /v1/videos/<video id>`,
   and play `GET /v1/videos/<video id>/content`.

5. Stop the server when the demo is over. While it runs, it holds one GPU node of the pool, and EDH jobs use the
   pool's other node:

   ```bash
   helm uninstall cosmos3 -n cosmos
   ```

## Hold GPU capacity (optional)

GPU capacity can run out in a Region: a g6e.4xlarge can be unavailable in every zone for half an hour. More instance
types for the pool, a capacity reservation and a pool pinned to the reservation's zone help.

1. List several single-GPU instance types for the pool in `<var file>`, in order of preference. Every type needs at
   least 44 GB of GPU memory for Cosmos 3 Nano, and the smallest type must fit the profiles' CPU and memory:

   ```hcl
   eks_edh_node_groups = {
     gpu = { instance_types = ["g6e.8xlarge", "g6e.4xlarge", "g7e.4xlarge"], max_size = 2 }
   }
   ```

2. When a GPU is free, create an open On-Demand Capacity Reservation for it. It is billed whether it is used or not,
   and any matching launch in that zone uses it, AWS Batch included:

   ```bash
   aws ec2 create-capacity-reservation \
     --instance-type g6e.8xlarge --instance-platform Linux/UNIX \
     --availability-zone <zone> --instance-count 1 \
     --instance-match-criteria open \
     --end-date-type limited --end-date <date>T00:00:00Z
   ```

3. Pin the pool to that zone, so that its nodes land in the reservation: add
   `subnet_ids = ["<private subnet in that zone>"]` to the `gpu` pool in `<var file>`.

4. Apply the cluster's root while no job runs, because a change of instance types or subnets replaces the pool's node
   group:

   ```bash
   terraform -chdir=cosmos-on-aws/infra apply -var-file=<var file>
   ```

## If something goes wrong

If `pai edh eks clusters` shows `not-approved`, or `pai edh doctor` warns that your settings name no EKS front door,
your computer lacks the team's EKS settings. [Get them](#get-the-teams-eks-settings).

If `pai edh doctor --aws` fails the cluster check `eks.cluster:<cluster name>`, fix the cluster's root, for example
`eks_kubernetes_version` or `eks_endpoint_public_access_cidrs`, then apply `edh-on-aws/eks` again.

A job that stays `Pending` is waiting for the EDH GPU pool to scale up from zero, which can take about 13 minutes.
After 10 minutes, the watch prints a hint.

If EDH refuses a job, its message names what to change, such as the GPU count, the image or an environment name.

If the portal's EKS job list is empty, add `?namespace=edh-jobs` to its address.

More problems and fixes are in [troubleshooting](troubleshooting.md#amazon-eks-problems).
