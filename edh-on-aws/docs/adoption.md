# Adoption guide: from the decision to the first desktop, and day 2

This guide is for a team that wants to use the Physical AI Toolchain (PAI) on an EDH cluster. It assumes only an EDH
26.11.x cluster installed in the team's AWS account and Region, with PAI deployed there or about to be. Nothing here
takes a property of one particular cluster or account as given: the Region, the network, the certificate, the
identity setup, the GPU types and the reservations are **adoption parameters** that the team decides (the worksheet
below), or that the tools read from EDH's own record (`/edh/<cluster_id>/` in SSM Parameter Store).

Each phase lists, per step, who does it, the command, how to check it and what to do when the check fails. The
details live in the [README](../README.md), the [one-time setup guide](one-time-setup.md), the
[onboarding guide](onboarding.md), the [user guide](user-guide.md) and the developer guide
[Run PAI training through EDH](training-jobs.md).

Contents: [Roles](#roles) · [Adoption-parameter worksheet](#adoption-parameter-worksheet) · [Phase 0: decide](#phase-0-decide) ·
[Phase 1: prerequisites](#phase-1-check-the-prerequisites) · [Phase 2: team settings](#phase-2-configure-once-per-team) ·
[Phase 3: PAI side](#phase-3-deploy-the-pai-side) · [Phase 4: one-time setup](#phase-4-apply-the-one-time-setup) ·
[Phase 5: desktop software and front doors](#phase-5-desktop-software-and-front-doors) · [Phase 6: first engineer](#phase-6-the-first-engineer-in-two-commands) ·
[Phase 7: validate](#phase-7-validate) · [Phase 8: day 2](#phase-8-operate-day-2)

## Roles

There is no ongoing EDH operator, and a team does not need one. Whoever installs EDH and PAI in the account (with
admin rights) applies PAI's side of EDH once; after that, engineers serve themselves: they create their desktops on
EDH's default stack, install the PAI software on them with `pai edh desktop install`, and run training with
`pai edh run`. An EDH administrator is needed again only to add or remove user accounts and, optionally, to register
PAI images as stacks. One person may hold several roles.

| Role | Owns | Typical commands |
|---|---|---|
| Account administrator | Account-wide settings: human identities on AWS, cost-allocation tags, service quotas, VPC Block Public Access | AWS console or CLI; steps `OP-A*` |
| EDH administrator | Admin rights on the EDH cluster and its AWS resources: network, IAM role attachments, projects, directory users, feature-flag overlays | `edh-on-aws/operator` (Terraform), the EDH admin portal, `pai edh admin user ...`, `pai edh admin stack ...` |
| PAI administrator | PAI's Terraform and resources (the desktop documents rendered from the team's site file, the job catalog's image lock, the EKS front doors), the rendered one-time setup, the team's EDH settings | `python3 -I edh-on-aws/desktop/render.py --site <file>`, `pai edh admin catalog images`, `terraform -chdir=edh-on-aws/infra apply`, `terraform -chdir=edh-on-aws/eks apply`, `pai edh admin bundle render`, `pai edh admin bundle verify`, `pai edh init --refresh` |
| PAI maintainers (optional) | PAI container images in Amazon ECR, the shared `/apps` environments, PAI desktop images | `pai edh env sync`, `pai edh image bake` |
| Team lead | Budgets, the availability default, whether to reserve capacity | Budget alerts, the worksheet |
| Engineer | Their own desktops, the PAI software on them, their jobs and containers | `pai edh login`, `pai edh desktop create --install`, `pai edh desktop install`, `pai edh run`, `pai edh runs`, `pai edh container ...` |

## Adoption-parameter worksheet

Fill it in before phase 1. "Discovered" means that `pai edh init` or `pai edh doctor --aws` reads it read-only from
EDH's SSM parameters; nothing has a built-in value that fits only one environment.

| Parameter | Decided by | Set or discovered | Recommendation | Where it goes |
|---|---|---|---|---|
| AWS account and Region | Account administrator | Must be EDH's; discovered from `/edh/<cluster_id>/configuration/Region` | No built-in Region: the CLI refuses to guess | `edh.region` (`pai edh init`), `aws_region` (infra) |
| EDH cluster id and release | EDH administrator | The id EDH was installed with; the release is discovered | Tested release: 26.11.x | `edh.clusterId`, `edh.version` (`pai edh init`), `edh_cluster_id` (infra) |
| Portal URL | EDH administrator | Discovered (`LoadBalancerDNSName`) | A trusted DNS name for the portal | `edh.endpoint` (`pai edh init`) |
| Certificate trust | EDH administrator | Publicly trusted: nothing to set. Private CA: a CA bundle. EDH's default self-signed certificate: a pin read from AWS Certificate Manager | A trusted certificate (step `OP-C1`) | `edh.caBundle` or `edh.tlsPinSha256` (`pai edh init --ca-bundle` / `--tls-pin-from-acm`) |
| Network topology | PAI administrator with the EDH administrator | A: a secondary CIDR on EDH's VPC. B: a peered PAI VPC | Topology A, with a CIDR that overlaps nothing PAI must reach | `edh_topology`, `pai_secondary_cidr` (infra) |
| PAI subnets and Availability Zones | PAI administrator | Computed from the CIDR and EDH's zones; zones are compared by AZ ID, because AZ names differ per account | Computed, not configured | infra; `edh.desktopSubnets` (`pai edh init`) |
| Human identity on AWS | Account administrator | Is IAM Identity Center in use? | Yes: per-user AWS identity on desktops. No: training goes through the Batch front door, and desktops use no personal AWS access | Step `OP-A1` |
| EDH users | EDH administrator | EDH's directory | Two-command onboarding | `pai edh admin user add` |
| Client access | EDH administrator | Client CIDRs or prefix lists; the VPC Block Public Access mode is read by `pai edh doctor --aws` | Exclusions only where block-ingress is on, for exactly EDH's public subnets | Steps `OP-N8`, `OP-N10`; `edh_clients_prefix_list_entries`, `vpc_bpa_subnet_exclusions` (infra) |
| Desktop project | PAI administrator with the EDH administrator | Created by step `OP-C4.1` with the desktop budget and EDH's default Ubuntu 24.04 stack | One PAI desktop project | `desktop_project` (infra), `edh.project` (`pai edh init --project`) |
| Software stack | Team lead | EDH's default Ubuntu 24.04 x86_64 stack, or a PAI GPU stack (needs an EDH admin) | EDH's default stack to start; PAI GPU stacks as an optional speed-up | `edh.softwareStackId` only when several PAI GPU stacks exist |
| GPU desktop types | Team lead with the PAI maintainers | The stack's profile; EDH's default profile allows `g7`, `g7e`, `g6e` and `g6` | Reference `g6e.4xlarge`; the single-GPU sizes of `g6e` and `g7`; multi-GPU sizes only on purpose; the fallback list is an ordered subset of the profile | `edh.instanceType`, `edh.fallbackInstanceTypes`; `pai edh admin stack create --families` |
| Availability default | Team lead | Workday hold (window and days configurable; EDH schedules run in UTC unless EDH's setup changed that), on-demand, or reserved | Workday hold | `edh.availabilityDefault`, `edh.workdayWindow` (`pai edh init --availability`) |
| Capacity reservations | Team lead with the PAI administrator | None by default. Optional targeted reservations that the PAI administrator owns, tagged `pai:protected=true` and `pai:capacity-use=edh-desktops`, with an EDH desktop subnet in each reservation's zone | Off | `capacity_reservations` or `existing_capacity_reservation_ids` (infra); `edh.reserved` from `terraform output reserved_desktop_settings` |
| Batch front door and job catalog | PAI administrator | Opt-in: one PAI queue per deployed Batch component (published by `isaac-lab-on-aws` and `isaac-gr00t-on-aws` with `enable_batch = true`), and the catalog entries to deploy (the defaults, plus `catalog_enabled`) | On once `gpu-check` passes | `enable_batch_front_door`, `catalog_enabled`, `catalog_adoption_values` (infra); the image lock (`pai edh admin catalog images`); `edh.batch`, `edh.runs`, `edh.catalog` (`pai edh init --refresh`) |
| EKS front door | PAI administrator | Opt-in per PAI EKS cluster: Kubernetes 1.36 or later, a private API endpoint, an EDH node pool | Off until a cluster meets the requirements | `edh-on-aws/eks` (one state per cluster); `edh.eks` (`pai edh init --refresh`) |
| Desktop software | PAI administrator | The site file (outside the repository): pai CLI repository and commit, Isaac Lab image, Isaac Sim mirror, the team's EDH settings; the scope (every desktop of the cluster, or with IAM Identity Center only the caller's own) | On; the owner scope where Identity Center exists | `desktop/site.example.json`, `render.py --site`; `enable_desktop_software`, `desktop_owner_principal_tag` (infra); steps `OP-A1`, `OP-A4`, `OP-I3` |
| Containers on desktops | PAI maintainers | PAI images in Amazon ECR; a read-only ECR policy on EDH's desktop role | Optional | `pai edh container policy` |
| Shared environments | PAI maintainers | `/apps/pai` on EDH's shared storage | Optional | `pai edh env sync` |
| Budgets and cost tags | Team lead | AWS Budgets per team; cost-allocation tags | A desktop budget linked to the desktop project | `desktop_budget_limit_usd`, `budget_alert_emails` (infra); step `OP-A2` |
| Quotas | Account administrator | G and VT On-Demand vCPUs for desktops and reservations; P vCPUs for training | Sized to the team | Service Quotas |
| Token secret | PAI administrator | `physical-ai/edh/<cluster_id>/<user>` in AWS Secrets Manager; the KMS key (`edh.tokenSecretKmsKeyId`) | The AWS managed key unless your policy requires a customer key | IAM policy and KMS grant of [onboarding.md](onboarding.md#where-the-token-is-kept) |

## Phase 0: decide

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 0.1 | Team lead | Read the [README](../README.md) and this guide; fill in the worksheet | Every row has a decision or "discovered" | Leave a row open only where the tools discover it |
| 0.2 | Team lead with the PAI administrator | Confirm the fit and the options: topology, identity, certificate trust, availability default, reservations yes or no, front door yes or no, PAI GPU stacks yes or no | The options are written down | Start without the optional parts; each can be added later without redoing the others |

## Phase 1: check the prerequisites

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 1.1 | EDH administrator | EDH 26.11.x installed and finished | `pai edh doctor --aws --cluster-id <cluster_id>`: `edh.ready`, `edh.version` | Finish or repair the EDH installation first |
| 1.2 | PAI administrator | EDH and PAI in the same account and Region | `edh.account-region` | Set `edh.region` or the AWS profile; PAI and EDH must share both |
| 1.3 | EDH administrator | Certificate trust chosen | `tls.verify` | Trusted certificate (`OP-C1`), a CA bundle, or a pin from ACM (`pai edh admin tls-pin --from-acm <arn>`); never turn verification off |
| 1.4 | EDH administrator; account administrator | The engineers' networks reach the portal and the DCV gateway; VPC Block Public Access known | `net.reach`; `network.bpa` | Client allow-list entries (`OP-N8`); subnet exclusions where block-ingress is on (`OP-N10`); or a private path (VPN, Direct Connect, Session Manager port forwarding) |
| 1.5 | Account administrator | IAM Identity Center or not | Decision recorded | Without it, desktops have no per-user AWS identity: training runs through the Batch front door, and the desktop role is never widened |
| 1.6 | Account administrator | Quotas for G and VT On-Demand vCPUs (and P vCPUs for training) | Service Quotas | Request an increase before the first desktops |
| 1.7 | Team lead | Someone with admin rights does the one-time setup; the licence terms of the desktop software (for example the NVIDIA Omniverse EULA that Isaac Sim shows at its first start) are reviewed before multi-user use | Named person; review done | No ongoing operator is needed; without admin rights the one-time setup cannot be applied |

## Phase 2: configure once per team

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 2.1 | PAI administrator (or the first engineer), with AWS read credentials | `pai edh init --cluster-id <cluster_id> --project <desktop_project> [--tls-pin-from-acm <certificate-arn> \| --ca-bundle <file>] --dry-run`, then the same without `--dry-run` | The diff shows only the `edh` block; `pai edh doctor` (`cfg.team`) | Without AWS credentials: `--endpoint https://<portal-host> --no-discover`. A certificate that the system does not trust needs a CA bundle or a pin: init never trusts what a connection shows it |
| 2.2 | PAI administrator | Commit the `edh` block to the team's own fork (never to a public repository) | `git diff config.json` shows no token, password, user name or AWS profile | Re-run init; it writes only the team keys |

In the team's fork, the public repository's hygiene test `tests/test_edh_hygiene.py::test_the_committed_edh_block_holds_no_identifying_value`
fails once the `edh` block holds the team's values; it protects the public repository, so deselect it in the fork
(`pytest --deselect tests/test_edh_hygiene.py::test_the_committed_edh_block_holds_no_identifying_value`).

## Phase 3: deploy the PAI side

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 3.1 | PAI administrator | PAI Foundation and the chosen components, as PAI's documentation describes; the Batch components with `enable_batch = true` (they publish `/<project_name>/scheduling/batch/<component>`) | Their own checks (`pai doctor`); `aws ssm get-parameters-by-path --path /<project_name>/scheduling/batch/` | See PAI's documentation |
| 3.2 | PAI administrator, with desktop software | Copy `edh-on-aws/desktop/site.example.json` to a file **outside** the repository, fill it in (`document_prefix` = `<project_name>-<environment>-edh-<cluster_id>-desktop-`, `settings_parameter` = `/<project_name>/edh/desktop-software`), then `python3 -I edh-on-aws/desktop/render.py --site <file>` | `render.py --site <file> --check`; the documents land in `edh-on-aws/desktop/build/` (ignored by Git) | The renderer names the invalid site value; never edit the output by hand |
| 3.3 | PAI administrator, with the front door | `pai edh admin catalog images --build --write-lock` (the run-contract layer on each catalog image, the image lock `catalog-images.auto.tfvars.json`) | The lock lists the image digests | `--dry-run` shows what it would push; `--builder podman` where the registry path is refused |
| 3.4 | PAI administrator | `edh-on-aws/infra/terraform.tfvars` from the example, every placeholder replaced, the parts you use switched on (`enable_desktop_software`, `enable_batch_front_door`, `enable_desktop_containers`); `terraform -chdir=edh-on-aws/infra init` and `apply` | The plan lists PAI-owned resources only; `terraform output catalog_front_door` | A check warning or precondition names the missing input, the render, or the pending setup step |
| 3.5 | PAI administrator | `pai edh admin bundle render` | Three files in `edh-on-aws/infra/build/` (runbook, steps, inputs of `edh-on-aws/operator`); `pai edh admin bundle verify` | Re-run `terraform apply`; the files hold account-specific ids: keep them out of version control |

## Phase 4: apply the one-time setup

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 4.1 | EDH administrator | The AWS-resource steps with `edh-on-aws/operator`: the CIDR association (`OP-N1`, topology A), the guardrail (`OP-I1`), the Batch submit policy (`OP-I2`, with the front door), the PAI desktop policies on EDH's desktop role (`OP-I3`: container pulls, desktop software reads), the optional run-records read policy (`OP-I4`), client prefix-list entries (`OP-N8`) | `pai edh admin bundle verify --aws`; `pai edh doctor --aws` (`iam.guardrail`) | The verification names the missing step and its command; apply it and verify again |
| 4.2 | Account administrator | The account steps: the PAI desktop user policy on the PAI developers' permission set and, for maintainers who bake images, the image policy (`OP-A1`); cost-allocation tags (`OP-A2`); the deny of changes to EDH-owned resources and the PAI documents (`OP-A3`); the owner-scope attribute (`OP-A4`, with IAM Identity Center); no public SSM document sharing (`OP-A5`) | `pai edh doctor --aws` (`software.*`) with a test user's identity | The permission set must hold no other `ssm:SendCommand` grant and no broad Systems Manager or EC2 rights |
| 4.3 | EDH administrator | `OP-N10` where block-ingress is on | `network.bpa` | Exclude exactly the listed subnets, never the whole VPC or the PAI subnets |
| 4.4 | EDH administrator | The EDH configuration steps: groups and users (`OP-C6`), the desktop project with the desktop budget and EDH's default Ubuntu 24.04 stack (`OP-C4.1`), the Batch allow-list (`OP-C5`, only on a cluster that also serves non-PAI users), the screenshot decision (`OP-C9`) | `pai edh doctor` with a test user's token: `catalog.stack`, `catalog.project`, `budget.desktop` | `catalog.stack` fails: attach EDH's default Ubuntu 24.04 stack to the desktop project (`OP-C4.1`) |
| 4.5 | PAI administrator | With reserved desktops: the IAM simulation of EDH's controller role (`OP-I1.1`, read only) | `pai edh admin bundle verify --aws`; `iam.desktop-reservations` | An explicit deny with the desktop tag means an older guardrail revision: attach the current one (`OP-I1`) |
| 4.6 | PAI administrator | Apply `edh-on-aws/infra` again: the PAI subnets, released to the Foundation once the guardrail is attached; then the front door's queues for the published components; then `pai edh init --refresh` | `terraform plan` without check warnings; `pai edh catalog` | The warning names the step that is still open |
| 4.7 | PAI administrator | `pai edh doctor --aws` with a test user's token | Exit 0; every warning has an accepted reason | Each failing check names its fix |

## Phase 5: desktop software and front doors

Engineers can start on EDH's default Ubuntu 24.04 x86_64 stack right away and install the PAI software themselves.
The optional parts add speed or reach.

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 5.1 | Engineer (test user) | `pai edh desktop create <name> --install`, then `pai edh desktop install <name> --smoke --accept-eula` once | `pai edh desktop install <name> --status`; `pai edh doctor --aws` (`software.settings`, `software.documents`, `software.runtime`) | The message names the cause: EDH's bootstrap not finished, EDH's driver missing or too old, no own AWS identity, not deployed. PAI never works around EDH's bootstrap |
| 5.2 | Engineer (test user), with the front door | `pai edh run gpu-check --watch` | Exit 0; `pai edh runs show @last` | `pai edh catalog` names why an entry is not ready |
| 5.3 | PAI administrator, per EKS cluster (optional) | The four applies of the [EKS front door](one-time-setup.md#eks-front-door), then `pai edh init --refresh` | `pai edh eks clusters`; `pai edh run gpu-check --backend eks --watch`; `pai edh doctor --aws` (`eks.*`) | `eks.cluster:<name>`: the version or the endpoint; `eks.access-entry:<name>`: extra policies or groups |
| 5.4 | An EDH admin (optional) | A PAI GPU stack: `pai edh admin stack create --from-base ubuntu2404 --yes`, or `--from-image <ami-id>` for a PAI image; attach it to the desktop project | `pai edh doctor`: `catalog.gpu-stack`, `catalog.gpu-profile` | `create --dry-run` shows every size it drops and why |
| 5.5 | PAI maintainer (optional) | A PAI desktop image: `pai edh image bake` (the plan), then `--execute --yes`, on a temporary desktop of project `pai-image-bake` (`enable_desktop_image_documents`, the image policy) | `pai edh image list`; a desktop of the candidate stack with `pai edh desktop install <desktop> --smoke --accept-eula` | The bake stops before creating anything when a document, the project or the policy is missing |
| 5.6 | PAI administrator, then EDH administrator (optional) | Containers on desktops: `enable_desktop_containers = true`; `OP-I3` attaches the read-only ECR policy | `pai edh container check`, then `pai edh container pull <image>:<tag>` | `check` names what the desktop lacks |
| 5.7 | EDH administrator, then PAI maintainer (optional) | Shared environments: create `/apps/pai` once, then `pai edh env sync` on one desktop per platform | `pai edh env status`; `module load pai` on a desktop | The command names the missing folder, group or platform |

## Phase 6: the first engineer in two commands

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 6.1 | EDH administrator | `pai edh admin user add <user> --email <address>`: a random initial password, shown once (or written into a new owner-only file with `--password-file`), and the next steps without any secret | The user exists (`pai edh admin user list`) | On a cluster with an existing directory, the directory's owner creates the account |
| 6.2 | Engineer | Change the initial password in the portal (My Account), then `pai edh login --user <user>` in the team's fork (or the full line from the next steps) | `pai edh whoami`; `pai edh doctor` | Exit 7: the certificate or the network (`tls.verify`, `net.reach`); exit 3: the password or the account |
| 6.3 | Engineer | `pai edh desktop create <name> --install` (workday hold by default; the PAI software installs after EDH's own setup), then `pai edh desktop connect <name>` | The desktop runs; the DCV client opens; `pai edh desktop install <name> --status` | A capacity refusal: accept the offered fallback type, or try later; `pai edh doctor` for stack, profile, project and budget |
| 6.4 | Engineer, with the front door | `pai edh catalog`, `pai edh run gpu-check --watch`, `pai edh runs show @last` | The job runs; EDH records the engineer as owner | `Feature not available`: the Batch allow-list (`OP-C5`); `pai edh doctor` (`batch.queues`, `catalog.readiness`) |

Every further engineer takes the same two commands: 6.1 by an EDH administrator, 6.2 by the engineer.

## Phase 7: validate

| Step | Owner | Action | Check | When it fails |
|---|---|---|---|---|
| 7.1 | PAI administrator | `pai edh admin bundle verify --aws` and `pai edh doctor --aws` | Exit 0 | Fix what they name, then repeat |
| 7.2 | Engineer | A desktop on EDH's default stack: private session, the PAI software installed with `pai edh desktop install` (an idempotent re-run, a cancel), Isaac Sim (or the team's tools) without admin rights, the three availability options, a stop and start, the capacity fallback, reserved desktops if used, containers with GPUs if used | Each item works as the [user guide](user-guide.md) describes | Record the failure with `pai edh doctor --json` (it contains no secrets) |
| 7.3 | Engineer, with the front doors | `gpu-check` and one smoke run per deployed entry complete on Batch (and EKS); EDH records the engineer as owner; outputs and records appear (`pai edh runs artifacts`); a user outside the allow-list is refused | `pai edh runs show <run id>` | `pai edh doctor` (`batch.*`, `catalog.*`, `eks.*`) |
| 7.4 | PAI administrator | Record the results generically: EDH release, date, pass or fail per item, no environment values | The team's own validation notes | — |

## Phase 8: operate (day 2)

| Event | Owner | What to do |
|---|---|---|
| Token renewal | Nobody | Automatic while the CLI is used; after a pause past the token's end, `pai edh login` |
| A new engineer, or one who leaves | EDH administrator | `pai edh admin user add` (phase 6), or `pai edh admin user remove <user>`: tokens revoked, account deleted, token secret deleted; also remove the user from the Batch allow-list |
| Image rollover (optional PAI images) | PAI maintainer, EDH admin | A new image N+1 (`pai edh image bake --execute --yes`), tested on the candidate stack (`pai edh desktop install <desktop> --smoke --accept-eula`), then `pai edh admin stack rollover --ami <new> --execute`; `--rollback` returns to N-1; `retire` removes old stacks |
| Reservation end dates | PAI administrator, team lead | The CLI warns a week ahead. A schedule change does not release a desktop from its reservation. Before the end date: extend the reservation; or have someone with EC2 rights set each stopped pinned desktop to open (`aws ec2 modify-instance-capacity-reservation-attributes --instance-id <id> --capacity-reservation-specification CapacityReservationPreference=open`); or delete the desktops and create them again without `--availability reserved` (the home directory stays) |
| Budgets and alerts | Team lead | AWS Budgets alerts; EDH refuses new desktops while the desktop project's budget is used up (`budget.desktop`) |
| EDH upgrade (a new cluster) | EDH administrator, PAI administrator | The upgrade steps `OP-U*`; `pai edh init --cluster-id <new_id>` again; `pai edh admin bundle verify --aws`; `pai edh doctor --aws`; users sign in again |
| PAI upgrade | PAI administrator | Render the desktop documents again, apply `edh-on-aws/infra` (and `edh-on-aws/eks`), render and apply a new revision of the one-time setup (only the changed steps), `pai edh init --refresh`; `pai edh env sync` for the shared environments; a token from an older scope is replaced by the next `pai edh login`; engineers re-run `pai edh desktop install` (only changed stages run) |
| A new catalog entry or image version | PAI administrator | `pai edh catalog compile --check`, `pai edh admin catalog images --build --write-lock`, apply `edh-on-aws/infra` (and `edh-on-aws/eks`), `pai edh init --refresh`. Remove an entry only when no run of it is active |
| A changed portal certificate | EDH administrator | `pai edh init` again (new pin, or none with a trusted certificate); users sign in again |
| Teardown | All | Users delete their desktops; the EKS front doors first (visibility tag off, then `edh-on-aws/eks` destroyed); then the steps `OP-T1` to `OP-T5` in order: remove PAI before EDH ([one-time setup guide](one-time-setup.md#teardown)) |
