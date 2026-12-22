# One-time setup

This connects the PAI Toolchain to an existing EDH 26.11.x cluster in the same AWS account and Region. An
administrator runs it once from a workstation.

Prerequisites on the workstation:

- Terraform CLI 1.10 or later
- AWS CLI v2, with credentials for an administrator of the account
- Python 3.10 or later and git

Before you start, make sure that:

- EDH has finished installing (`/edh/<cluster_id>/cdk_completed` is `true`), DCV high scale is on, and your IP is in
  the prefix list `<cluster_id>-Clients-IP_V4`;
- you have admin rights on EDH and on the account, an NVIDIA NGC API key for the Isaac Lab image, and On-Demand vCPU
  quota for G instances;
- you have a free /16 to /24 range for the PAI Toolchain that overlaps none of EDH's ranges (`10.0.0.0/16`,
  `10.1.0.0/16` and `100.64.0.0/16` are refused);
- no PAI Foundation already runs in this account in its default `create` network mode. If one does, stop: switching it
  to `existing` removes its VPC.

## 1. Install the CLI

```bash
GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://github.com/aws-samples/sample-the-physical-ai-toolchain-on-aws.git
cd sample-the-physical-ai-toolchain-on-aws
python3 -m venv .venv && source .venv/bin/activate && pip install -e .
export AWS_DEFAULT_REGION=<region>
```

## 2. Get the portal certificate pin

Skip this if the EDH portal has a publicly trusted certificate. Otherwise read the certificate ARN from the 443
listener of the load balancer named in `/edh/<cluster_id>/configuration/LoadBalancerArn`, and print its pin:

```bash
pai edh admin tls-pin --from-acm <certificate ARN>
```

## 3. Enter your EDH cluster's connection details

1. Copy the example site file:

   ```bash
   cp edh-on-aws/desktop/site.example.json ~/pai-site.json
   ```

2. Edit `~/pai-site.json` and set these keys; leave the others as they are:

   ```json
   {
     "cluster_id": "<cluster id>",
     "document_prefix": "physical-ai-dev-edh-<cluster id>-desktop-",
     "pai_cli": { "repository": "https://github.com/<org>/<repository>.git", "commit": "<git rev-parse HEAD>" },
     "edh": { "endpoint": "https://<portal host>", "tls_pin_sha256": "<pin from step 2>", "region": "<region>" }
   }
   ```

3. Generate the desktop install scripts from it:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json
   ```

[The site file](../desktop/README.md#the-site-file) describes every key.

## 4. Deploy the PAI Toolchain's resources next to EDH

1. Copy the example settings:

   ```bash
   cp edh-on-aws/infra/terraform.tfvars.example edh-on-aws/infra/terraform.tfvars
   ```

2. Edit `edh-on-aws/infra/terraform.tfvars`:

   ```hcl
   aws_region                    = "<region>"
   edh_cluster_id                = "<cluster id>"
   pai_secondary_cidr            = "<free range>/16"
   desktop_budget_limit_usd      = "<monthly limit in USD>"
   budget_alert_emails           = ["<team address>"]
   enable_desktop_software       = true
   enable_batch_front_door       = true
   acknowledge_edh_vpc_lifecycle = true   # only if EDH's installer created the VPC
   ```

3. Deploy:

   ```bash
   terraform -chdir=edh-on-aws/infra init
   terraform -chdir=edh-on-aws/infra apply
   ```

The apply also writes three files to `edh-on-aws/infra/build/`, named after your prefix (default `physical-ai-dev`)
and cluster id:

- `<prefix>-<cluster_id>.bundle.md`, the setup runbook: every remaining setup step, with your names, ARNs and
  ready-to-run commands. Steps 5 and 6 below follow it.
- `<prefix>-<cluster_id>.operator.tfvars.json`, the input for step 5.
- `<prefix>-<cluster_id>.bundle.json`, the same runbook for tools.

Warnings such as "bundle step pending" are expected until step 7. Keep `terraform.tfvars`, `build/` and the site file
out of Git.

## 5. Connect EDH's network and roles to the PAI Toolchain

EDH owns its VPC and IAM roles, so the few changes on EDH's side live in a separate Terraform folder,
`edh-on-aws/operator`: it adds the PAI Toolchain's address range to EDH's VPC and attaches the PAI Toolchain's guardrail,
job and desktop policies to EDH's roles.

1. Go to the folder and create `backend.tf` from the example:

   ```bash
   cd edh-on-aws/operator
   cp backend.tf.example backend.tf
   ```

2. Edit `backend.tf` and point it at your Terraform state bucket:

   ```hcl
   terraform {
     backend "s3" {
       bucket       = "<state bucket>"
       key          = "edh-on-aws/operator/<cluster id>.tfstate"
       region       = "<region>"
       use_lockfile = true
       encrypt      = true
     }
   }
   ```

3. Copy the values that step 4 generated:

   ```bash
   cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
   ```

4. Review the plan (it should show only the address range and the policy attachments), then apply:

   ```bash
   terraform init
   terraform plan
   terraform apply
   cd ../..
   ```

## 6. Create the user group and the desktop project in EDH

Sign in to the EDH portal as an EDH administrator. The runbook sections OP-C6 and OP-C4.1 list the same actions with
your values.

1. Open `https://<portal host>/admin/groups` and create the group `pai-users`. If EDH uses an existing Active
   Directory or OpenLDAP, create the group there instead.
2. Add your own EDH user, and every engineer who will use the PAI Toolchain, to `pai-users`. Engineers without an EDH
   account can also be created from the CLI, which generates a one-time password and puts them into `pai-users`:

   ```bash
   pai edh login --user <admin user> --role operator
   pai edh admin user add <user> --email <email>
   ```

3. Open `https://<portal host>/admin/projects`, create the project `pai`, allow the group `pai-users` and link the AWS
   budget `<prefix>-edh-desktops`.
4. In the same project, add EDH's default software stack Ubuntu 24.04 (x86_64). Engineers then create their desktops
   in project `pai` on that stack.

## 7. Create the PAI Toolchain's subnets

The PAI Toolchain's GPU jobs and the Foundation run in their own private subnets inside EDH's VPC, in the address
range that step 5 added. They could not be created in step 4, because the range was not yet part of EDH's VPC and the
guardrail was not yet attached. Running the same apply again now creates one private subnet per Availability Zone in
which EDH has a private subnet, with route tables that send outbound traffic through EDH's NAT gateway. It then
publishes the subnets for step 8.

```bash
terraform -chdir=edh-on-aws/infra apply
```

## 8. Deploy the Foundation and Isaac Lab on the PAI Toolchain's network

The Foundation is the PAI Toolchain's shared base layer: the S3 buckets for datasets, checkpoints and models, the ECR
repositories and the IAM roles that every training component uses. With `network_mode = "existing"` it uses the
subnets that step 7 published instead of creating a VPC of its own. Isaac Lab, deployed with `enable_batch = true`,
then adds the GPU compute environment on AWS Batch that EDH submits the jobs to, and the build project for its
training image. Keep the same `project_name` and `environment` in every component (defaults `physical-ai` and `dev`).

1. Deploy the Foundation:

   ```bash
   terraform -chdir=foundation/infra init
   terraform -chdir=foundation/infra apply -var="aws_region=<region>" -var="network_mode=existing" \
     -var="existing_network_release_parameter=/physical-ai/edh/network-release"
   ```

2. Deploy Isaac Lab with AWS Batch:

   ```bash
   terraform -chdir=isaac-lab-on-aws/infra init
   terraform -chdir=isaac-lab-on-aws/infra apply -var="aws_region=<region>" -var="enable_batch=true"
   ```

3. Build the Isaac Lab training image once. The build runs in the AWS CodeBuild project that the Isaac Lab deployment created and
   takes 30 to 60 minutes; the EDH Catalog jobs `gpu-check` and `isaac-lab-ppo` run this image. Store your NGC API key,
   upload the repository as the build source, and start the build:

   ```bash
   aws secretsmanager create-secret --name physical-ai/ngc-api-key --secret-string "<NGC API key>" --region <region>

   zip -qr /tmp/source.zip . -x ".git/*" "*/node_modules/*" "*/.terraform/*" "*/terraform.tfstate*"
   aws s3 cp /tmp/source.zip s3://physical-ai-dev-datasets-<account id>/codebuild-source/source.zip --region <region>

   aws codebuild start-build --project-name physical-ai-dev-isaac-lab-build --region <region> \
     --environment-variables-override "name=NGC_SECRET_NAME,value=physical-ai/ngc-api-key,type=PLAINTEXT" \
     --source-type-override S3 \
     --source-location-override physical-ai-dev-datasets-<account id>/codebuild-source/source.zip
   ```

   The build is done when the CodeBuild console shows it as Succeeded and ECR holds
   `physical-ai/isaac-lab:3.0.0-beta2-g1`. The full sequence, including how to follow the build, is in
   [Steps 2 to 4 of the Isaac Lab guide](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-2-store-ngc-api-key).

4. Optional, for GR00T fine-tuning: deploy `isaac-gr00t-on-aws/infra` with `enable_batch=true` and build its
   training container, as in
   [Steps 2 and 3 of the GR00T Batch guide](../../isaac-gr00t-on-aws/batch-training-guide.md#step-2-deploy-gr00t-infrastructure),
   in EDH's Region.

## 9. Deploy the EDH Catalog jobs

EDH Catalog jobs are the ready-made training jobs that engineers start with `pai edh run`. This step makes them
available through EDH.

1. Prepare the job images. This adds a small run recorder to each image, which keeps every run's status, logs and
   outputs, and pins the exact image versions the jobs will use:

   ```bash
   pai edh admin catalog images gpu-check isaac-lab-ppo --project-name physical-ai --build --write-lock
   ```

   With GR00T deployed, also name `gpu-check-gr00t` and `gr00t-n17-finetune`. The pinned versions are written to
   `edh-on-aws/infra/catalog-images.auto.tfvars.json`; do not commit that file.

2. Register the jobs with AWS Batch:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

   This creates a job queue for each component and a job definition for each job whose image you prepared.

## 10. Sign in and check

```bash
pai edh login --user <user> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>
pai edh doctor --aws
```

Every check should pass (29 in the reference deployment); a failing check prints its fix.

## 11. Run the first job and set up a desktop

```bash
pai edh run gpu-check --watch
```

In the EDH portal, create a desktop in the project `pai` with the Ubuntu 24.04 stack and a g6e or g7 size. When it
shows Running, install the software. Use an AWS identity that holds the policy `pai-dev-edh-<cluster_id>-desktop-user`
from step 4, not your admin identity:

```bash
pai edh desktop install <desktop>
```

## Optional additions

Each of these can be added later without repeating the steps above: [teammates](onboarding.md#add-a-teammate),
[GR00T on UR3 data](example-ur3-arm.md), [Isaac Lab Arena images](tutorials/score-g1-in-arena.md#build-the-arena-images-once),
[your own EDH Catalog jobs](catalog-onboarding.md), [jobs on EKS](run-on-eks.md#connect-your-eks-cluster-once),
[team settings in your fork](reference/configuration.md), [reserved desktops](reference/operations.md#reserved-desktops-and-their-reservations),
[containers on desktops](../containers/README.md), [a shared `pai` in `/apps`](../env/README.md) and
[baked desktop images](../images/pai-isaacsim6/README.md). To make the desktop and training budgets count spend,
activate the cost-allocation tags once with the `aws ce` command in runbook section OP-A2. If a step fails, see
[troubleshooting](troubleshooting.md).
