# The setup runbook, step by step (reference)

Status (2026-12-21): [partly tested live](../../README.md#validation-status). The AWS steps that
`edh-on-aws/operator` applies ran live, except the client allow-list entries. The EDH configuration and account steps
are not tested live.

What you get: every runbook step, with its owner, when it is required, how to apply it and whether it ran live.
Reading it all takes about 15 minutes (an estimate).

Look a step up here when the runbook, a Terraform plan warning or `pai edh doctor` names its id.
[Set up PAI on your EDH cluster](../one-time-setup.md) has the setup in order.

## How the runbook works

Each `terraform -chdir=edh-on-aws/infra apply` writes three files into `edh-on-aws/infra/build/`, which Git
ignores. `<prefix>` is `<project_name>-<environment>`, `physical-ai-dev` by default.

| File | What it holds | Who reads it |
|---|---|---|
| `<prefix>-<cluster_id>.bundle.md` | The runbook: every step with its exact commands, most with a check and an undo | You |
| `<prefix>-<cluster_id>.bundle.json` | The same steps, machine-readable | `pai edh admin bundle verify` |
| `<prefix>-<cluster_id>.operator.tfvars.json` | The inputs of the EDH-side Terraform folder | `edh-on-aws/operator` |

- Each step has an id, an owner and a label: Required, Recommended, Optional or Pending. A pending step waits for a
  later apply, such as the PAI route tables after OP-N1.
- The commands carry your own account's values, such as the VPC and role names.
- The runbook has a revision and a digest. After a PAI or EDH upgrade, apply only the steps that changed.
- Apply OP-N1, OP-N8 and OP-I1 to OP-I4 with `edh-on-aws/operator` ([how](../../operator/README.md#use)), or with
  the runbook's AWS CLI lines. Never use both for one step.
- Each EDH configuration step (OP-C) says how to apply it. Most use the EDH admin portal, or `pai edh` commands
  under your EDH admin sign-in.
- `terraform plan` in `edh-on-aws/infra` warns about open steps, for example "Bundle step OP-I1 pending".
- `pai edh admin bundle render` writes the same files from `terraform output`. You need it only when
  `write_bundle_files = false`.

The files hold no secrets, but they do hold account-specific ids: never commit them.

```bash
pai edh admin bundle verify --aws   # not tested live
```

With your AWS credentials, it checks every AWS step by its effect, read only. It exits 9 while a required step is
missing; a step that is not required only warns. It lists the EDH configuration and account steps as manual. The
tested check is `pai edh doctor --aws`: 29 checks passed live.

## Every step

In these titles, the secondary CIDR is PAI's extra address range inside EDH's network. A project is an EDH desktop
project; PAI's is `pai` by default (`desktop_project`).
[Words used in these docs](architecture.md#words-used-in-these-docs) explains the other terms.

### Network steps

| Step | Title in the runbook | Owner | Required | Applied by | Tested live |
|---|---|---|---|---|---|
| OP-N1 | Associate the PAI secondary CIDR with the EDH VPC | EDH administrator | Yes, in `edh_vpc` | `edh-on-aws/operator` | Yes |
| OP-N2 | PAI creates its private subnets in the secondary CIDR (done by PAI's Terraform) | PAI administrator | Yes, in `edh_vpc` | `edh-on-aws/infra` | Yes |
| OP-N3 | PAI route tables send 0.0.0.0/0 to EDH's NAT gateway (done by PAI's Terraform) | PAI administrator | Yes, in `edh_vpc` | `edh-on-aws/infra` | Yes |
| OP-N4 | Give the PAI route tables an S3 gateway endpoint (recommended) | EDH administrator | Recommended | AWS CLI | No |
| OP-N8 | Allow PAI machine clients in EDH's client prefix list | EDH administrator | Only with `edh_clients_prefix_list_entries` | `edh-on-aws/operator` | No |
| OP-N9 | Keep every PAI CIDR out of every EDH trusted-VPC prefix list | EDH administrator | Yes; act only on an overlap | A plan check; AWS CLI on an overlap | No |
| OP-N10 | Exclude EDH's internet-facing public subnets from VPC Block Public Access, where it blocks ingress | EDH administrator | Only with `vpc_bpa_subnet_exclusions` | AWS CLI | No |
| OP-P1 | Accept PAI's VPC peering request | EDH administrator | Yes, in `peered` | AWS CLI | No |
| OP-P2 | Route the PAI VPC CIDRs to the peering from EDH's private route tables | EDH administrator | Yes, in `peered` | AWS CLI | No |

### Permission steps on EDH's roles

| Step | Title in the runbook | Owner | Required | Applied by | Tested live |
|---|---|---|---|---|---|
| OP-I1 | Attach the PAI guardrail to EDH's controller role | EDH administrator | Yes; recommended on other EDH roles | `edh-on-aws/operator` | Yes, on eight EDH roles |
| OP-I1.1 | Prove by IAM policy simulation that EDH can launch reserved desktops but cannot change their reservations (read only) | PAI administrator | Only with reserved desktops | A check: `pai edh admin bundle verify --aws` | No |
| OP-I2 | Attach the PAI Batch submit policy to EDH's controller role | EDH administrator | With `enable_batch_front_door` | `edh-on-aws/operator` | Yes |
| OP-I3 | Attach the PAI desktop policies (container pulls, desktop software reads) to EDH's desktop role | EDH administrator | With `enable_desktop_software` or `enable_desktop_containers` | `edh-on-aws/operator` | Yes |
| OP-I4 | Attach the read-only policy for PAI run records and run outputs to EDH's desktop role (optional) | EDH administrator | Recommended, with the job catalog | `edh-on-aws/operator` | Yes (attached) |

### EDH configuration steps

| Step | Title in the runbook | Owner | Required | Applied by | Tested live |
|---|---|---|---|---|---|
| OP-C1 | Give the EDH portal a trusted certificate and DNS name (recommended) | EDH administrator | Recommended | EDH's own certificate procedure | No |
| OP-C6 | Create the PAI directory groups; give each engineer an EDH user | EDH administrator | Yes | EDH admin portal, or `pai edh admin user add` | No |
| OP-C4.1 | Create the PAI desktop project, link the desktop budget and attach EDH's Ubuntu 24.04 stack | EDH administrator | Yes | EDH admin portal: Admin > Projects | No |
| OP-C5 | Limit EDH's Batch pages and API to the PAI users | EDH administrator | Only with `batch_allowed_users` | AWS CLI (an SSM parameter) | No |
| OP-C9 | Decide on desktop screenshots (attestation) | EDH administrator | Recommended | A written decision | Nothing to run |
| OP-C8 | Hardening, only if this cluster has HPC queues for other users: restrict capacity_reservation_id on them | EDH administrator | Optional; listed only with reserved desktops | EDH's queue settings | No |

### Optional desktop images and stacks

| Step | Title in the runbook | Owner | Required | Applied by | Tested live |
|---|---|---|---|---|---|
| OP-C7 | Bake the PAI desktop image (optional) | PAI maintainers | Optional | `pai edh image bake` | No |
| OP-C2 | Create the PAI VDI profiles for PAI desktop images | EDH administrator | Optional | `pai edh admin stack create`, or the EDH admin portal | No |
| OP-C3.2 | Create or update the candidate stack pai-isaacsim6-candidate | EDH administrator | Optional | `pai edh admin stack register` | No |
| OP-C4.2 | Attach pai-isaacsim6-candidate to project pai-image-bake | EDH administrator | Optional | EDH admin portal | No |
| OP-C3.3 | Create or update the user stack pai-isaacsim6 | EDH administrator | Optional | `pai edh admin stack register` | No |
| OP-C3.4 | Create or update the lite stack pai-isaacsim6-lite | EDH administrator | Optional | `pai edh admin stack register` | No |
| OP-C4.3 | Attach the PAI stacks to project `<desktop_project>` | EDH administrator | Optional | EDH admin portal | No |

### Account steps

| Step | Title in the runbook | Owner | Required | Applied by | Tested live |
|---|---|---|---|---|---|
| OP-A1 | Give engineers their own AWS identity (recommended) | Account administrator | Recommended | IAM Identity Center, or `aws iam attach-role-policy` | No |
| OP-A2 | Activate the cost-allocation tags | Account administrator (payer account) | Yes | AWS CLI | No |
| OP-A3 | Keep PAI identities away from EDH-owned resources (recommended) | Account administrator | Recommended | Your own deny policies | No |
| OP-A4 | Carry each engineer's EDH user name as a principal tag (owner scope of the PAI desktop software) | Account administrator | Only in the owner scope | IAM Identity Center attributes | No |
| OP-A5 | Block public sharing of SSM documents in this Region (recommended) | Account administrator | Recommended | AWS CLI | No |

OP-A1 is where the install permission goes. Put it on a separate install identity, never on the identity that
applies `edh-on-aws/infra` ([why](security.md#the-identities-you-need)).

The runbook also holds the teardown (OP-T1 to OP-T5) and the EDH upgrade steps (OP-U1 to OP-U3).
[Remove PAI from an EDH cluster](operations.md#remove-pai-from-an-edh-cluster) and
[Upgrade EDH to a new cluster](operations.md#upgrade-edh-to-a-new-cluster-bluegreen) explain them.

## The PAI network inside EDH's VPC

`edh_topology` chooses where PAI's network lives. With `edh_vpc` (default, tested live), PAI's private subnets sit in
an extra address range of EDH's VPC, the secondary CIDR. With `peered` (not tested live), PAI keeps the Foundation's
own VPC and joins it to EDH's VPC by peering (OP-P1 and OP-P2).

Choose the PAI address range (`pai_secondary_cidr`) before the first apply:

- a /16 to /24 range that overlaps no CIDR of EDH's VPC and no network that PAI must reach;
- nothing that overlaps 10.0.0.0/16, 10.1.0.0/16, 100.64.0.0/16 or a range in `additional_blocked_cidrs`: the plan
  refuses it;
- from the same RFC 1918 block as the VPC's primary CIDR, from 100.64.0.0/10, or publicly routable. AWS refuses
  other ranges, and a plan check warns.

What each network step does:

- OP-N1 adds the range to EDH's VPC. Do it only after EDH's install has finished: an install trusts every range that
  is associated at install time.
- If EDH's installer created the VPC, set `acknowledge_edh_vpc_lifecycle = true`. It confirms that you remove PAI
  before you uninstall EDH. Without it, PAI creates no subnet there.
- OP-N2 and OP-N3 happen on the next `edh-on-aws/infra` apply. That apply creates one private subnet per zone of
  EDH's private subnets, routed only to EDH's NAT gateway in that zone.
- PAI hands these subnets to the Foundation only after the guardrail is on EDH's controller role (OP-I1).
- OP-N4 adds an S3 gateway endpoint, so data and image layers avoid NAT data charges. It is an AWS CLI step outside
  `edh-on-aws/operator`.
- OP-N8 adds the ranges in `edh_clients_prefix_list_entries` to EDH's network allow-list,
  `<cluster_id>-Clients-IP_V4`. `edh-on-aws/operator` refuses 0.0.0.0/0 and any range wider than /8.
- OP-N9 keeps PAI's range out of EDH's trusted-network lists. A new EDH install into the same VPC adds it again, so
  remove it at once (OP-U1).
- OP-N10 is for VPC Block Public Access: see [below](#only-if-vpc-block-public-access-is-on).

## Desktop software: what the setup creates

`enable_desktop_software = true` in `edh-on-aws/infra` creates these, all PAI-owned. Render the install scripts from
your site file before that apply: `python3 -I edh-on-aws/desktop/render.py --site <site file>`.

| What | Name | What it is for |
|---|---|---|
| Install scripts (SSM Command documents) | `<prefix>-edh-<cluster_id>-desktop-<key>`, with the keys `setup`, `addon-ros2`, `addon-docker`, `addon-isaaclab-image`, `status`, `cancel` and `logs` | What `pai edh desktop install` sends; private to the account |
| Runtime library | `<prefix>-edh-<cluster_id>-desktop-runtime` | Shared code of the scripts; each one checks its SHA-256 before use |
| Log group | `/aws/ssm/<prefix>-edh-<cluster_id>-desktop` | The install output, one stream per step |
| Settings parameter | `/<project_name>/edh/desktop-software` | Script names, versions, the release and the release floor; pai and every script read it |
| Install permission (PAI desktop user policy) | `pai-<environment>-edh-<cluster_id>-desktop-user`, path `/<project_name>/` | Lets one AWS identity send PAI's scripts to this cluster's desktops, and nothing else |
| Desktop read policy | `pai-<environment>-edh-<cluster_id>-desktop-read-<revision>` | Lets EDH's desktop role read the settings, the runtime library and optional mirrors; never `ssm:SendCommand` |
| Image policy (with `enable_desktop_image_documents`) | `pai-<environment>-edh-<cluster_id>-desktop-image` | For image bakes: the setup, add-on and image scripts on desktops of project `pai-image-bake` only, and their private images |

- `enable_desktop_image_documents = true` also adds the image scripts `image-prepare` and `image-generalize`.
- The policies are created unattached. The runbook attaches the install permission to your install identity (OP-A1)
  and the read policy to EDH's desktop role (OP-I3).
- With `enable_desktop_containers = true`, OP-I3 also attaches a read-only Amazon ECR pull policy
  ([containers: AWS access](../../containers/README.md#aws-access)).
- Desktops need AWS CLI v2, which EDH's bootstrap installs.

## Training through EDH on AWS Batch: what the setup creates

`enable_batch_front_door = true` in `edh-on-aws/infra` creates these, all PAI-owned and tagged `pai:protected=true`:

- One job queue per deployed Batch component, named `pai-<environment>-<component>`. `isaac-lab-on-aws` and
  `isaac-gr00t-on-aws` publish their components, `isaac-lab` and `gr00t`, when `enable_batch = true`.
- The job definitions of the deployable catalog entries, named `pai-<environment>-<entry id>`. Each has its own job
  role and its image locked by digest.
- A log group for the catalog jobs, and the run-records bucket.
- The submit policy, unattached. The runbook attaches it to EDH's controller role once (OP-I2). It names PAI's
  queues and job definitions by prefix, so a new component or entry never changes it.

A queue cancels a job that AWS Batch can never place, such as one that asks for more vCPUs than any instance has. It
waits 600 seconds by default (`batch_front_door_unschedulable_cancel_seconds`). A job that waits for capacity is
never canceled.

- `catalog_enabled` lists the entries to deploy. Without it, the catalog's default entries are deployed.
- `catalog_adoption_values` holds values only you can supply, such as a default dataset. Never put a secret there.
- `batch_front_door_queues` adds queues for compute environments that no PAI component publishes.
- `terraform output catalog_front_door` names, per entry, why it is not deployed and what to do.

Remove a component from training through EDH before you destroy it: AWS Batch cannot delete a compute environment
that a queue still uses. [Turn on training through EDH](../one-time-setup.md#turn-on-training-through-edh) has the
steps in order.

## Only if VPC Block Public Access is on

Some accounts turn on VPC Block Public Access for a whole Region. Then EDH's internet-facing portal and DCV gateway
cannot be reached, and connections time out. This section is not tested live.

Check the mode first. `off` means there is nothing to do:

```bash
aws ec2 describe-vpc-block-public-access-options --region <region> --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' --output text   # not tested live
```

- `pai edh doctor --aws` shows the mode and every exposed subnet without an exclusion.
- List the EDH public subnets to expose in `vpc_bpa_subnet_exclusions`, each with the mode `allow-bidirectional`.
  Step OP-N10 then holds one exclusion command per subnet.
- In `block-bidirectional` mode, also list the NAT gateway's subnet, with the mode `allow-egress`.
- Exclude subnets only, never the whole VPC. Never exclude the PAI subnets: they are private and need no exclusion.
- Users on a private path need no exclusion: a VPN, AWS Direct Connect or Session Manager port forwarding. It is the
  only way when the account allows no exclusions.

## Reserved desktops: the policy simulation

Reserved desktops are optional and off by default. They launch into targeted On-Demand Capacity Reservations that
`edh-on-aws/infra` creates (`capacity_reservations`) or tags (`existing_capacity_reservation_ids`). Both get
`pai:protected=true` and `pai:capacity-use=edh-desktops`. The plan refuses reservations that EDH created.

> **Warning:** A reservation is billed around the clock, used or not. Set its `end_date` when you create it.

Before the first reserved desktop, run the simulation of step OP-I1.1. It reads policies only:

```bash
pai edh admin bundle verify --aws   # not tested live
```

| Simulated call by EDH's controller role | Expected result |
|---|---|
| Launch into a `pai:protected` reservation without the desktop tag | `explicitDeny` |
| Launch into a reservation with both tags | `allowed` |
| Cancel, modify, tag or untag a reservation with both tags | `explicitDeny` for each |

- `implicitDeny` on the tagged launch means that EDH's own controller policy, a permissions boundary or a service
  control policy refuses it.
- `explicitDeny` there means that an older guardrail revision without the desktop exemption is attached. Attach the
  current one (OP-I1).
- The simulation needs `iam:SimulatePrincipalPolicy` on EDH's controller role. `pai edh doctor --aws` reports the
  same result.
- Any EDH user can name a reservation by its id, so its seats are shared. Keep the reserved desktops at or below the
  reservation's instance count.

[Reserved desktops and their reservations](operations.md#reserved-desktops-and-their-reservations) covers end dates
and renewals.

## With a team: who usually does which step

Working alone, you hold every role. A team may split them like this:

| Role | Owns | Runbook steps and commands |
|---|---|---|
| Account administrator | Account-wide settings: identities, cost-allocation tags, quotas, VPC Block Public Access | OP-A1 to OP-A5 |
| EDH administrator | Admin rights on EDH and its AWS resources: network, role attachments, projects, users | The OP-N, OP-P, OP-I and OP-C steps not listed elsewhere; `edh-on-aws/operator`, `pai edh admin user` |
| PAI administrator | PAI's Terraform and resources: desktop software, image lock, EKS connection, the runbook | OP-N2, OP-N3, OP-I1.1; `edh-on-aws/infra`, `pai edh admin catalog images`, `pai edh admin bundle verify` |
| PAI maintainers (optional) | PAI container images, the shared `/apps` environments, PAI desktop images | OP-C7; `pai edh env sync`, `pai edh image bake` |
| Team lead | Budgets, the availability default, whether to reserve capacity | None |
| Engineer | Their own desktops, the software on them, their jobs | None; `pai edh login`, `pai edh desktop install`, `pai edh run` |

After the setup, an EDH administrator is needed only to add or remove users and, optionally, to register PAI images
as stacks.

## Next

- [Set up PAI on your EDH cluster](../one-time-setup.md)
- [Security and identities](security.md)
- [Keep it running](operations.md)
