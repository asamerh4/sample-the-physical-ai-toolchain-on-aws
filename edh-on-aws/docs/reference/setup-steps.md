# The setup runbook

Each apply of `edh-on-aws/infra` writes the setup runbook: every remaining setup step, with your names, ARNs and
ready-to-run commands. The [one-time setup](../one-time-setup.md) follows it in order. This page explains each step,
for when the runbook, a Terraform plan warning or `pai edh doctor` names its id.

## How the runbook works

The apply writes three files into `edh-on-aws/infra/build/`, which Git ignores. `<prefix>` is
`<project_name>-<environment>`, `physical-ai-dev` by default.

- `<prefix>-<cluster_id>.bundle.md` is the runbook that you read: every step with its exact commands, most of them
  with a check and an undo.
- `<prefix>-<cluster_id>.bundle.json` holds the same steps for `pai edh admin bundle verify`.
- `<prefix>-<cluster_id>.operator.tfvars.json` holds the inputs of `edh-on-aws/operator`, the Terraform folder for
  EDH's side.

The files hold no secrets, but they do hold account-specific ids, so never commit them.

Each step has an id, an owner and a label: Required, Recommended, Optional or Pending. A pending step waits for a
later apply, such as the route tables after OP-N1. The commands carry your own account's values, such as the VPC and
role names. `terraform plan` in `edh-on-aws/infra` warns about open steps, for example "Bundle step OP-I1 pending".

The runbook has a revision and a digest. After an upgrade of the PAI Toolchain or of EDH, apply only the steps that
changed.

Apply OP-N1, OP-N8 and OP-I1 to OP-I4 either with `edh-on-aws/operator` ([how](../../operator/README.md#apply-the-changes)) or with
the runbook's AWS CLI lines, never both for one step. Each EDH configuration step (OP-C) says how to apply it. Most
use the EDH admin portal, or `pai edh` commands under your EDH admin sign-in.

`pai edh admin bundle render` writes the same files from `terraform output`. You need it only when
`write_bundle_files = false`.

With your AWS credentials, this command checks every AWS step by its effect, read only:

```bash
pai edh admin bundle verify --aws
```

It exits 9 while a required step is missing, and only warns about a step that is not required. It lists the EDH
configuration and account steps as manual. The command has not run live. The one-time setup checks with
`pai edh doctor --aws` instead (29 checks in the reference deployment).

## Every step

Apart from OP-N1, OP-N2, OP-N3, OP-I1, OP-I2, OP-I3 and OP-I4, none of these steps has run live. The
[glossary](architecture.md#words-used-in-these-docs) explains the terms.

### Network steps

An EDH administrator owns the network steps, except OP-N2 and OP-N3, which the apply of `edh-on-aws/infra` does
itself. OP-N1 to OP-N3 are required in the default topology, `edh_vpc`, and OP-P1 and OP-P2 in `peered`.

- **OP-N1** adds the PAI Toolchain's secondary CIDR to EDH's VPC, with `edh-on-aws/operator`. Apply it only after
  EDH's install has finished, because an install trusts every range that is associated at install time.
- **OP-N2** and **OP-N3** happen on the next apply of `edh-on-aws/infra`. It creates one private subnet per zone of
  EDH's private subnets, with route tables that send 0.0.0.0/0 only to EDH's NAT gateway in that zone. If EDH's
  installer created the VPC, the apply creates no subnet until you set `acknowledge_edh_vpc_lifecycle = true`. That
  setting confirms that you will remove the PAI Toolchain before you uninstall EDH. The subnets go to the Foundation
  only after the guardrail is on EDH's controller role (OP-I1).
- **OP-N4** (recommended) gives the PAI Toolchain's route tables an S3 gateway endpoint, so that data and image layers
  avoid NAT data charges. It is an AWS CLI step outside `edh-on-aws/operator`.
- **OP-N8** (only with `edh_clients_prefix_list_entries`) lets the PAI Toolchain's machine clients reach EDH. It adds
  the ranges of that variable to EDH's client prefix list, `<cluster_id>-Clients-IP_V4`. `edh-on-aws/operator` applies
  it and refuses 0.0.0.0/0 and any range wider than /8.
- **OP-N9** (required) keeps every PAI Toolchain CIDR out of EDH's trusted-VPC prefix lists. A plan check watches it,
  and you act with the AWS CLI only on an overlap. A new EDH install into the same VPC adds the range again, so
  remove it at once (OP-U1).
- **OP-N10** (only with `vpc_bpa_subnet_exclusions`) excludes EDH's internet-facing public subnets from VPC Block
  Public Access where it blocks ingress, with the AWS CLI. See
  [Only if VPC Block Public Access is on](#only-if-vpc-block-public-access-is-on).
- **OP-P1** and **OP-P2** (only in `peered`) accept the PAI Toolchain's VPC peering request, and route its VPC CIDRs
  to the peering from EDH's private route tables. Both use the AWS CLI.

### Permission steps on EDH's roles

An EDH administrator applies these with `edh-on-aws/operator`, except the read-only check OP-I1.1.

- **OP-I1** (required) attaches the guardrail to EDH's controller role. It is recommended on EDH's other roles with
  account-wide EC2 or capacity rights ([the guardrail](security.md#the-guardrail)).
- **OP-I1.1** (only with reserved desktops) proves by IAM policy simulation that EDH can launch reserved desktops but
  cannot change their reservations. `pai edh admin bundle verify --aws` runs it
  ([the policy simulation](#reserved-desktops-the-policy-simulation)).
- **OP-I2** (required with `enable_batch_front_door`) attaches the Batch submit policy to EDH's controller role.
- **OP-I3** (required with `enable_desktop_software` or `enable_desktop_containers`) attaches the desktop policies,
  for container pulls and desktop software reads, to EDH's desktop role.
- **OP-I4** (recommended with the job catalog) attaches the read-only policy for run records and run outputs to EDH's
  desktop role.

### EDH configuration steps

An EDH administrator owns these. Each step says how to apply it.

- **OP-C1** (recommended) gives the EDH portal a trusted certificate and DNS name, with EDH's own certificate
  procedure. Nobody then needs a certificate pin.
- **OP-C6** (required) creates the PAI Toolchain's directory groups and gives each engineer an EDH user, in the EDH
  admin portal or with `pai edh admin user add`.
- **OP-C4.1** (required) creates the PAI Toolchain's desktop project, links the desktop budget and attaches EDH's
  Ubuntu 24.04 stack, in the EDH admin portal under Admin > Projects. The project is `pai` by default
  (`desktop_project`).
- **OP-C5** (only with `batch_allowed_users`) limits EDH's Batch pages and API to the PAI Toolchain's users. It sets
  an SSM parameter with the AWS CLI.
- **OP-C9** (recommended) is a written decision on desktop screenshots (attestation), with nothing to run.
- **OP-C8** (optional) is hardening, only if this cluster has HPC queues for other users: restrict
  `capacity_reservation_id` on them in EDH's queue settings. The runbook lists it only with reserved desktops.

### Optional desktop images and stacks

These optional steps serve only the PAI Toolchain's own
[desktop images](../../images/pai-isaacsim6/README.md). The PAI Toolchain's maintainers bake the image, and an EDH
administrator does the rest.

- **OP-C7** bakes the desktop image, with `pai edh image bake`.
- **OP-C2** creates the VDI profiles for these images, with `pai edh admin stack create` or in the EDH admin portal.
- **OP-C3.2**, **OP-C3.3** and **OP-C3.4** create or update the candidate stack `pai-isaacsim6-candidate`, the user
  stack `pai-isaacsim6` and the lite stack `pai-isaacsim6-lite`, with `pai edh admin stack register`.
- **OP-C4.2** attaches `pai-isaacsim6-candidate` to the project `pai-image-bake`, and **OP-C4.3** attaches the PAI
  Toolchain's stacks to the project `<desktop_project>`, both in the EDH admin portal.

### Account steps

An account administrator owns these. OP-A2 belongs to the payer account.

- **OP-A1** (recommended) gives engineers their own AWS identity, with IAM Identity Center or
  `aws iam attach-role-policy`. The install permission goes there. Put it on a separate install identity, never on
  the identity that applies `edh-on-aws/infra` ([why](security.md#the-identities-you-need)).
- **OP-A2** (required) activates the cost-allocation tags, with the AWS CLI.
- **OP-A3** (recommended) keeps the PAI Toolchain's identities away from EDH-owned resources, with your own deny
  policies.
- **OP-A4** (only in the owner scope) carries each engineer's EDH user name as a principal tag, through IAM Identity
  Center attributes. The owner scope of the desktop software relies on it.
- **OP-A5** (recommended) blocks public sharing of SSM documents in this Region, with the AWS CLI.

The runbook also holds the teardown (OP-T1 to OP-T5) and the EDH upgrade steps (OP-U1 to OP-U3).
[Remove the PAI Toolchain from an EDH cluster](operations.md#remove-the-pai-toolchain-from-an-edh-cluster) and
[Upgrade EDH to a new cluster](operations.md#upgrade-edh-to-a-new-cluster-bluegreen) explain them.

## The PAI Toolchain's network inside EDH's VPC

`edh_topology` chooses where the PAI Toolchain's network lives. With `edh_vpc`, the default, its private subnets sit
in an extra address range of EDH's VPC, the secondary CIDR. With `peered`, it keeps the Foundation's own VPC and joins
it to EDH's VPC by peering (OP-P1 and OP-P2). `peered` has not run live.

Choose the address range, `pai_secondary_cidr`, before the first apply. It must be a /16 to /24 range that overlaps
no CIDR of EDH's VPC and no network that the PAI Toolchain must reach. The plan refuses a range that overlaps
10.0.0.0/16, 10.1.0.0/16, 100.64.0.0/16 or a range in `additional_blocked_cidrs`.

Take the range from the same RFC 1918 block as the VPC's primary CIDR, from 100.64.0.0/10, or from publicly routable
addresses. AWS refuses other ranges, and a plan check warns about them.

## Desktop software: what the setup creates

`enable_desktop_software = true` in `edh-on-aws/infra` creates the following, all owned by the PAI Toolchain. Render
the install scripts from your site file before that apply:

```bash
python3 -I edh-on-aws/desktop/render.py --site <site file>
```

The apply then creates:

- The install scripts, SSM Command documents named `<prefix>-edh-<cluster_id>-desktop-<key>`, with the keys `setup`,
  `addon-ros2`, `addon-docker`, `addon-isaaclab-image`, `status`, `cancel` and `logs`. `pai edh desktop install`
  sends them, and they are private to the account.
- The runtime library `<prefix>-edh-<cluster_id>-desktop-runtime`, the shared code of the scripts. Each script checks
  its SHA-256 before use.
- The log group `/aws/ssm/<prefix>-edh-<cluster_id>-desktop`, with the install output, one stream per step.
- The settings parameter `/<project_name>/edh/desktop-software`: script names, versions, the release and the release
  floor. pai and every script read it.
- The install permission, the desktop user policy `pai-<environment>-edh-<cluster_id>-desktop-user` on the path
  `/<project_name>/`. It lets one AWS identity send the scripts to this cluster's desktops, and nothing else.
- The desktop read policy `pai-<environment>-edh-<cluster_id>-desktop-read-<revision>`. It lets EDH's desktop role
  read the settings, the runtime library and optional mirrors, never `ssm:SendCommand`.
- With `enable_desktop_image_documents = true`, the image scripts `image-prepare` and `image-generalize`, and the
  image policy `pai-<environment>-edh-<cluster_id>-desktop-image`. For image bakes, that policy allows the setup,
  add-on and image scripts on desktops of the project `pai-image-bake` only, and their private images.

The policies are created unattached. The runbook attaches the install permission to your install identity (OP-A1)
and the read policy to EDH's desktop role (OP-I3). With `enable_desktop_containers = true`, OP-I3 also attaches a
read-only Amazon ECR pull policy ([containers: AWS access](../../containers/README.md#aws-access)).

Desktops need AWS CLI v2, which EDH's bootstrap installs.

## Training through EDH on AWS Batch: what the setup creates

`enable_batch_front_door = true` in `edh-on-aws/infra` creates the following, all owned by the PAI Toolchain and
tagged `pai:protected=true`. [Step 4](../one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) of the
one-time setup turns it on, and [step 9](../one-time-setup.md#9-deploy-the-edh-catalog-jobs) adds the queues and job
definitions.

- One job queue per deployed Batch component, named `pai-<environment>-<component>`. `isaac-lab-on-aws` and
  `isaac-gr00t-on-aws` publish their components, `isaac-lab` and `gr00t`, when you deploy them with
  `enable_batch = true`.
- The job definitions of the deployable EDH Catalog jobs, named `pai-<environment>-<entry id>`. Each has its own job
  role and its image locked by digest.
- A log group for the EDH Catalog jobs, and the run-records bucket.
- The submit policy, unattached. The runbook attaches it to EDH's controller role once (OP-I2). It names the queues
  and job definitions by prefix, so a new component or EDH Catalog job never changes it.

A queue cancels a job that AWS Batch can never place, such as one that asks for more vCPUs than any instance has. It
waits 600 seconds by default (`batch_front_door_unschedulable_cancel_seconds`). A job that waits for capacity is
never canceled.

Three settings and one output shape what gets deployed:

- `catalog_enabled` lists the EDH Catalog jobs to deploy. Without it, the catalog's default jobs are deployed.
- `catalog_adoption_values` holds values only you can supply, such as a default dataset. Never put a secret there.
- `batch_front_door_queues` adds queues for compute environments that no component of the PAI Toolchain publishes.
- `terraform output catalog_front_door` names, for each EDH Catalog job, why it is not deployed and what to do.

Remove a component from training through EDH before you destroy it, because AWS Batch cannot delete a compute
environment that a queue still uses
([remove a component](operations.md#remove-a-component-from-training-before-you-destroy-it)).

## Only if VPC Block Public Access is on

Some accounts turn on VPC Block Public Access for a whole Region. EDH's internet-facing portal and DCV gateway then
cannot be reached, and connections time out. This path has not run live.

Users on a private path need no exclusion: a VPN, AWS Direct Connect or Session Manager port forwarding. A private
path is the only way when the account allows no exclusions. Otherwise, exclude EDH's public subnets:

1. Check the mode. `off` means that there is nothing to do:

   ```bash
   aws ec2 describe-vpc-block-public-access-options --region <region> \
     --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' \
     --output text
   ```

   `pai edh doctor --aws` also shows the mode, and every exposed subnet without an exclusion.

2. Edit `edh-on-aws/infra/terraform.tfvars` and list the EDH public subnets to expose, each with the mode
   `allow-bidirectional`:

   ```hcl
   vpc_bpa_subnet_exclusions = {
     "<EDH public subnet id>"  = "allow-bidirectional"
     "<NAT gateway subnet id>" = "allow-egress"   # only in block-bidirectional mode
   }
   ```

   Exclude subnets only, never the whole VPC. Never exclude the PAI Toolchain's subnets: they are private and need no
   exclusion.

3. Apply `edh-on-aws/infra`, which writes the exclusions into runbook step OP-N10:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

4. Run the AWS CLI commands of runbook step OP-N10, one exclusion command per subnet.

## Reserved desktops: the policy simulation

Reserved desktops are optional and off by default. They launch into targeted On-Demand Capacity Reservations that
`edh-on-aws/infra` creates (`capacity_reservations`) or tags (`existing_capacity_reservation_ids`). Both get
`pai:protected=true` and `pai:capacity-use=edh-desktops`. The plan refuses reservations that EDH created.

Set a reservation's `end_date` when you create it, because a reservation is billed around the clock, used or not.

Before the first reserved desktop, run the simulation of step OP-I1.1. It reads policies only, and needs
`iam:SimulatePrincipalPolicy` on EDH's controller role:

```bash
pai edh admin bundle verify --aws
```

The command has not run live, and `pai edh doctor --aws` reports the same result. For EDH's controller role, the
simulation expects three results:

- A launch into a `pai:protected` reservation without the desktop tag gives `explicitDeny`.
- A launch into a reservation with both tags gives `allowed`.
- Cancelling, modifying, tagging or untagging a reservation with both tags gives `explicitDeny` for each.

If the tagged launch gives `implicitDeny`, EDH's own controller policy, a permissions boundary or a service control
policy refuses it. If it gives `explicitDeny`, an older guardrail revision without the desktop exemption is attached.
Attach the current one (OP-I1).

Any EDH user can name a reservation by its id, so its seats are shared. Keep the number of reserved desktops at or
below the reservation's instance count.
[Reserved desktops and their reservations](operations.md#reserved-desktops-and-their-reservations) covers end dates
and renewals.

## With a team: who usually does which step

Working alone, you hold every role. A team may split them as follows. The first four are the owners that the runbook
names.

- **Account administrator**: account-wide settings, such as identities, cost-allocation tags, quotas and VPC Block
  Public Access. Runbook steps OP-A1 to OP-A5.
- **EDH administrator**: admin rights on EDH and its AWS resources, such as the network, the role attachments,
  projects and users. The OP-N, OP-P, OP-I and OP-C steps not listed elsewhere, `edh-on-aws/operator` and
  `pai edh admin user`.
- **PAI administrator**: the PAI Toolchain's Terraform and resources, such as the desktop software, the image lock,
  the EKS connection and the runbook. OP-N2, OP-N3 and OP-I1.1, `edh-on-aws/infra`, `pai edh admin catalog images`
  and `pai edh admin bundle verify`.
- **PAI maintainers** (optional): the PAI Toolchain's container images, the shared `/apps` environments and its
  desktop images. OP-C7, `pai edh env sync` and `pai edh image bake`.
- **Team lead**: budgets, the availability default, and whether to reserve capacity. No runbook steps.
- **Engineer**: their own desktops, the software on them, and their jobs. No runbook steps, only `pai edh login`,
  `pai edh desktop install` and `pai edh run`.

No one has to operate the integration after the setup. An EDH administrator is needed only to add or remove users
and, optionally, to register desktop images of the PAI Toolchain as stacks.
