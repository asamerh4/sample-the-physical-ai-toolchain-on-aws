# One-time setup guide: connecting PAI to an EDH cluster

This guide is for whoever installs EDH and the Physical AI Toolchain (PAI) in an AWS account and connects them,
once, with admin rights. There is **no ongoing operator role**: after this setup, engineers create, start, share and
delete their desktops themselves (on EDH's default Ubuntu 24.04 x86_64 stack), install the PAI software on them with
`pai edh desktop install`, and run training through EDH's container front doors with `pai edh run`. An EDH
administrator is needed afterwards only for new user accounts and the optional PAI images and stacks.

The setup's steps name four owners, who may be one person:

- the **EDH administrator**: admin rights on the EDH cluster and on its AWS resources (VPC, IAM roles, catalog,
  directory, feature-flag overlays);
- the **PAI administrator**: PAI's Terraform, PAI's AWS resources and the rendered setup;
- the **account administrator**: account-wide settings (identities and permission sets, cost-allocation tags,
  quotas, Systems Manager settings);
- the **PAI maintainers** (optional): PAI container images, the shared `/apps` environments and PAI desktop images.

Engineers need none of this: they follow [onboarding.md](onboarding.md), the [user guide](user-guide.md) and the
developer guide [Run PAI training through EDH](training-jobs.md). The [adoption guide](adoption.md) puts this setup
into the whole path of a new team, from the decision to day-2 operations.

Contents: [Ground rules](#ground-rules) · [Before you start](#before-you-start) ·
[The setup, step by step](#the-setup-step-by-step) · [Desktop software](#desktop-software) ·
[Batch front door and the job catalog](#batch-front-door-and-the-job-catalog) · [EKS front door](#eks-front-door) ·
[The portal URL and the certificate pin](#the-portal-url-and-the-certificate-pin) · [Users](#users) ·
[The guardrail](#the-guardrail) · [Capacity reservations](#capacity-reservations-for-reserved-desktops) ·
[VPC Block Public Access](#vpc-block-public-access) · [Software lifecycle](#software-lifecycle) ·
[EDH upgrades](#edh-upgrades-bluegreen) · [Teardown](#teardown)

## Ground rules

1. **PAI never writes what EDH owns.** PAI's Terraform (`edh-on-aws/infra`, `edh-on-aws/eks`) only reads EDH's
   settings and creates PAI-owned resources. Everything on EDH's side is a numbered step of the one-time setup
   (`OP-*`), applied with the installer's own credentials. `tests/test_edh_ownership_boundary.py` enforces this for
   every Terraform root of the repository.
2. **Each step is verified by effect.** `pai edh admin bundle verify --aws` and `pai edh doctor --aws` read the
   result (IAM policy simulation, EC2, EKS and SSM reads); they do not trust a checkbox. Optional steps never fail
   the verification.
3. **An EDH admin token stays with its owner.** Administrator commands (`pai edh admin user|stack`) run with an EDH
   administrator's own token from `pai edh login --user <admin> --role operator`: 8 hours, not renewable, kept in
   the OS keychain or an owner-only file, never in CI, Terraform state or Secrets Manager, and apart from the same
   person's regular token. Run `pai edh logout --role operator` when you are done.
4. **Private by default.** PAI subnets are private, desktops have no public IP addresses, TLS verification is always
   on, EKS front doors need a private API endpoint, and the only internet-facing endpoints are EDH's own (portal and
   DCV gateway), restricted to the client networks on EDH's allow-list.
5. **Users act with their own identity.** Desktop software is installed with each engineer's own AWS identity
   (never the desktops' shared role), and front-door jobs run under the engineer's EDH sign-in: EDH records the
   owner of every job and shows users only their own.

## Before you start

| Check | Owner | How |
|---|---|---|
| EDH 26.11.x installed and finished (`/edh/<cluster_id>/cdk_completed` is `true`) | EDH administrator | `pai edh doctor --aws` (`edh.ready`, `edh.version`) |
| EDH and PAI in the same account and Region | PAI administrator | `edh.account-region` |
| DCV high scale on (installer default) | EDH administrator | `edh.high-scale` |
| The cluster serves only teams who trust each other | EDH administrator | Decision |
| Engineers' networks are on EDH's client allow-list (`<cluster_id>-Clients-IP_V4`) | EDH administrator | A test connection; `net.reach` |
| VPC Block Public Access: off, or subnet exclusions planned for the portal and DCV gateway subnets | Account administrator | `network.bpa` |
| A secondary CIDR for the PAI subnets that overlaps nothing PAI must reach | PAI administrator with the EDH administrator | `pai_secondary_cidr` validation |
| Service quotas for G and VT On-Demand vCPUs cover desktops plus training | Account administrator | Service Quotas |
| The PAI administrator's AWS identity has the read permissions of `pai edh init` and `pai edh doctor --aws` (SSM parameters under `/edh/<cluster_id>/` and `/<project_name>/edh/`, EC2, EKS and Elastic Load Balancing describes, `iam:SimulatePrincipalPolicy` and `iam:ListAttachedRolePolicies` on EDH's roles) | Account administrator | A doctor run without `skip` results |
| Python 3.10 or later with this repository installed (`pip install -e .`, which brings PyYAML for `pai edh catalog compile`) | PAI administrator | `pai edh --help` |

## The setup, step by step

| # | Who | What | Verified by |
|---|---|---|---|
| 1 | PAI administrator (or the team's first engineer) | Write the team's EDH settings once: `pai edh init --cluster-id <cluster_id> [--tls-pin-from-acm <certificate-arn>] --project <desktop_project>` (`--dry-run` shows the diff first). It reads EDH's own record read-only and writes the `edh` block of `config.json`; commit it to the team's own fork, never to a public repository. | `pai edh doctor --aws` (`cfg.team`, `edh.team`) |
| 2 | PAI administrator, with desktop software | Render the PAI desktop documents from a site file kept **outside** the repository: copy [`desktop/site.example.json`](../desktop/site.example.json), set `cluster_id`, `document_prefix` = `<project_name>-<environment>-edh-<cluster_id>-desktop-`, `settings_parameter` = `/<project_name>/edh/desktop-software`, the pai CLI repository and commit, and the team's EDH settings, then `python3 -I edh-on-aws/desktop/render.py --site <site file>` ([`desktop/README.md`](../desktop/README.md)). | `render.py --site <file> --check`; the plan of step 4 refuses documents rendered for another root |
| 3 | PAI administrator, with the Batch front door | Lock the catalog's images: `pai edh admin catalog images --build --write-lock` appends the run-contract layer to each catalog image in ECR (never moving a tag) and writes `edh-on-aws/infra/catalog-images.auto.tfvars.json` ([`catalog/job-layer/README.md`](../catalog/job-layer/README.md)). Values only you can supply (staged model archives, a default dataset) go into `catalog_adoption_values`. | The lock file; `terraform output catalog_front_door` after step 4 |
| 4 | PAI administrator | Copy `edh-on-aws/infra/terraform.tfvars.example` to `terraform.tfvars` (ignored by Git), replace every placeholder (`aws_region`, `edh_cluster_id`, `pai_secondary_cidr`, `desktop_budget_limit_usd`, `budget_alert_emails`) and switch on the parts you use (`enable_desktop_software`, `enable_desktop_containers`, `enable_batch_front_door`), then `terraform -chdir=edh-on-aws/infra init` and `apply`. | The plan shows PAI-owned resources only |
| 5 | PAI administrator | `pai edh admin bundle render` writes the three files of the setup into `edh-on-aws/infra/build/`: the runbook, the steps and the inputs of `edh-on-aws/operator`, with a revision and a digest. They hold account-specific ids: keep them out of version control. | `pai edh admin bundle verify` |
| 6 | EDH administrator | Apply the AWS-resource steps with `edh-on-aws/operator` (see its README): associate the PAI CIDR (`OP-N1`), attach the guardrail (`OP-I1`), and, when listed, the Batch submit policy (`OP-I2`), the PAI desktop policies on EDH's desktop role (`OP-I3`: the read-only ECR policy and the desktop software read policy), the optional run-records read policy (`OP-I4`) and client prefix-list entries (`OP-N8`). | `pai edh admin bundle verify --aws`; `pai edh doctor --aws` (`iam.guardrail`) |
| 7 | EDH administrator; account administrator | Only where VPC Block Public Access blocks ingress: exclude exactly the listed EDH public subnets (`OP-N10`). Account administrator: the account steps (`OP-A*`): per-user AWS identities with the PAI desktop user policy and, for maintainers, the image policy (`OP-A1`); cost-allocation tags (`OP-A2`); keeping PAI identities away from EDH-owned resources and the PAI desktop documents (`OP-A3`); the principal tag of the owner scope (`OP-A4`, only with `desktop_owner_principal_tag`); no public sharing of SSM documents (`OP-A5`, recommended). | `network.bpa`; `pai edh doctor --aws` (`software.*`) |
| 8 | EDH administrator | The EDH configuration steps of the runbook: the PAI directory groups and users (`OP-C6`), the PAI desktop project with the desktop budget and **EDH's default Ubuntu 24.04 (x86_64) stack** attached (`OP-C4.1`), the Batch allow-list (`OP-C5`, only on a cluster that also serves non-PAI users), the screenshot decision (`OP-C9`) and, recommended, a trusted portal certificate (`OP-C1`). | `pai edh doctor` with a test user's token (`catalog.stack`, `catalog.project`, `budget.desktop`) |
| 9 | PAI administrator | With reserved desktops: the IAM simulation of EDH's controller role (`OP-I1.1`, read only), run by `pai edh admin bundle verify --aws`. | `pai edh doctor --aws` (`iam.desktop-reservations`) |
| 10 | PAI administrator | Apply `edh-on-aws/infra` again: it creates the PAI subnets in the new CIDR and, once the guardrail is attached, releases them to the Foundation. Then apply the Foundation and components as their READMEs describe (the Batch components with `enable_batch = true` publish `/<project_name>/scheduling/batch/<component>`, which the front door reads), and `edh-on-aws/infra` once more for the front door's queues. Then the team runs `pai edh init --refresh`, which writes the deployment's team blocks (`edh.batch`, `edh.runs`, `edh.catalog`, `edh.eks`). | `terraform plan` without check warnings; `pai edh catalog` |
| 11 | PAI administrator, per cluster, optional | The EKS front door: see [EKS front door](#eks-front-door) (four applies, one state per cluster). | `pai edh eks clusters`; `pai edh doctor --aws` (`eks.*`) |
| 12 | Optional | Containers on desktops ([`containers/README.md`](../containers/README.md)); shared environments (an EDH administrator creates `/apps/pai` once: `sudo install -d -m 2775 -g pai-image-owners /apps/pai`, then a PAI maintainer runs `pai edh env sync` on one desktop per platform); a PAI GPU stack (`pai edh admin stack create --from-base ubuntu2404 --yes`, or `--from-image <ami-id>`); PAI desktop images (`OP-C7`, `pai edh image bake`, [`images/pai-isaacsim6/README.md`](../images/pai-isaacsim6/README.md)). | `pai edh env status`; `pai edh doctor` (`catalog.gpu-stack`, `catalog.gpu-profile`) |
| 13 | PAI administrator | Final check with a test user's token and your AWS credentials: `pai edh admin bundle verify --aws` (every AWS step) and `pai edh doctor --aws` (the integration end to end). Every check passes or warns with a reason you accept. | Exit code 0 |

## Desktop software

Engineers install Isaac Sim, Isaac Lab, rootless containers with the NVIDIA Container Toolkit and the pai CLI on
their own EDH desktops with `pai edh desktop install <desktop>` (or `pai edh desktop create <name> --install`). The
CLI sends PAI-owned **SSM Command documents** with SSM Run Command, with the engineer's **own AWS identity**; EDH's
user data, bootstrap hooks and run-command features are never used, and the documents never install a GPU driver,
change the kernel or reboot a desktop: they wait for EDH's bootstrap and check the driver EDH installed.

What `enable_desktop_software = true` in `edh-on-aws/infra` creates, all PAI-owned:

| Resource | Name | Purpose |
|---|---|---|
| SSM Command documents | `<project>-<env>-edh-<cluster_id>-desktop-<key>`: `setup`, `addon-ros2`, `addon-docker`, `addon-isaaclab-image`, `status`, `cancel`, `logs` (`image-prepare` and `image-generalize` only with `enable_desktop_image_documents`) | What users send; private to the account, every content change a new default version |
| Runtime library document | `<project>-<env>-edh-<cluster_id>-desktop-runtime` | The shared code of the documents. Nobody sends it: each document's first step reads it with the desktop's role and refuses it unless its SHA-256 matches the value pinned in that step |
| Log group | `/aws/ssm/<project>-<env>-edh-<cluster_id>-desktop` | SSM's output, one stream per step |
| Settings parameter | `/<project_name>/edh/desktop-software` | Document names, versions and revisions, the release and the release floor (`min_release`); the CLI and every document read it |
| User policy (unattached) | `pai-<env>-edh-<cluster_id>-desktop-user`, path `/<project_name>/` | `ssm:SendCommand` with exactly the user documents, on instances tagged `edh:ClusterId=<cluster_id>` and `edh:NodeType=dcv_node` (in the owner scope also `edh:JobOwner` = the caller's principal tag); denies every other document (`NoOtherDocuments`), shell sessions on cluster nodes, EDH tag changes and changes to the PAI documents |
| Desktop read policy (unattached, revisioned) | `pai-<env>-edh-<cluster_id>-desktop-read-<revision>` | For EDH's desktop role: `ssm:GetParameter` on the settings parameter, `ssm:GetDocument` on the runtime library, and the optional Isaac Sim mirror object. Never `ssm:SendCommand` |
| Image policy (unattached, optional) | `pai-<env>-edh-<cluster_id>-desktop-image` | For PAI maintainers who bake images: the setup and image documents on desktops of the image-bake project only, and private, `pai:protected` AMIs of them |

The one-time setup attaches the user policy to the PAI developers' permission set or role (`OP-A1`), the desktop
read policy to EDH's desktop role (`OP-I3`), and the image policy to the image owners only (`OP-A1`). Rules for the
permission set that carries the user policy: no other `ssm:SendCommand` grant and no broad Systems Manager or EC2
rights (a policy cannot take away rights granted elsewhere), no role that trusts `sts:TagSession` from other
principals, and never the principal that applies `edh-on-aws/infra`. Desktops need AWS CLI v2 (EDH's bootstrap
installs it) to read the runtime library and the settings parameter.

**Scope.** Without `desktop_owner_principal_tag` a PAI user may install on every desktop of the cluster (the
`cluster` scope; the documents still act only for the desktop's EDH owner). With IAM Identity Center, set
`desktop_owner_principal_tag` and add the attribute of step `OP-A4`: then each engineer reaches only the desktops
whose `edh:JobOwner` is their own EDH user name.

**Releases.** Each render carries the release of [`desktop/versions.env`](../desktop/versions.env); the settings
parameter's floor `desktop_software_min_release` defaults to the current release, so desktops refuse older
document versions. After a release that fixes a document, delete the retired versions:
`aws ssm list-document-versions --name <document>`, then
`aws ssm delete-document --name <document> --document-version <n>`.

## Batch front door and the job catalog

The Batch front door lets engineers submit PAI training to AWS Batch with their EDH sign-in, from a laptop or a
desktop, without AWS credentials. EDH lists only queues and job definitions tagged `edh:visibility:<cluster_id>=true`,
records the signed-in user as each job's owner, and shows users only their own jobs.

`enable_batch_front_door = true` in `edh-on-aws/infra` creates:

- one PAI-owned queue per Batch component that is deployed: `isaac-lab-on-aws` and `isaac-gr00t-on-aws` publish
  `/<project_name>/scheduling/batch/<component>` when `enable_batch = true`; the queue names start with `pai-`, run at
  the priority of the component's own queue and cancel jobs that cannot be placed after 600 seconds;
- the job definitions of the deployable catalog entries (`<prefix><entry id>`, for example `pai-dev-gpu-check`), each
  with its own job role;
- the run-records bucket, with a write deny for everything but the run contract;
- the stable, unattached submit policy, which the one-time setup attaches once (`OP-I2`) and which does not change
  when components or entries are added.

`batch_front_door_queues` adds or overrides components by hand. `catalog_enabled` chooses entries beyond the
catalog's defaults, and `terraform output catalog_front_door` says per entry whether it is deployed and, if not, why
and what to do. Remove a component from the front door (apply `edh-on-aws/infra` without it) **before** destroying
the component. Engineers use `pai edh catalog` and `pai edh run <entry>` ([training-jobs.md](training-jobs.md));
`pai edh batch` keeps working for raw definitions.

## EKS front door

`edh-on-aws/eks` (one Terraform state per cluster, module [`modules/eks-front-door`](../modules/eks-front-door/))
lets EDH's "Amazon EKS Containers" run PAI GPU jobs on a PAI EKS cluster that runs **Kubernetes 1.36 or later** and
has a **private API endpoint**. Everything it creates is PAI-owned:

1. an access entry for EDH's controller role (Kubernetes group `pai-edh-submitters`, **no access policy**);
2. the namespace `edh-jobs`, with a Role for exactly the calls EDH makes (Jobs: create, get, list, delete; Pods:
   list);
3. a quota, limits and a priority class that never preempts;
4. a NetworkPolicy that allows DNS, the Pod Identity agent and TCP 443 to public addresses only;
5. one Pod Identity role that reads the configured S3 prefixes and writes only under
   `<outputs bucket>/edh-runs/<profile>/`;
6. native admission policies (a ValidatingAdmissionPolicy and a MutatingAdmissionPolicy; no Kyverno) that complete
   EDH's Job from a job profile (GPU limit, EDH pool, tolerations, a service account without an API token,
   `/dev/shm`, deadline, retry rules, TTL, priority, output variables) and refuse every other Job.

The order of applies, per cluster:

1. `edh-on-aws/infra` (it publishes EDH's cluster id, controller role ARN and controller security group under
   `/<project_name>/edh/`, so only this root reads EDH's own tree).
2. The cluster's own root. For Cosmos (`cosmos-on-aws/infra`): `eks_endpoint_public_access_cidrs` (required; `[]` for
   a private endpoint), `eks_kubernetes_version` 1.36 or later (default 1.37), `eks_edh_node_groups`, EDH's
   controller security group id appended to `eks_cluster_api_ingress_security_group_ids`, and the IAM role that runs
   Terraform in `eks_admin_principal_arns` (this root gives the cluster's creator no access entry, so without it the
   Helm releases of the same apply fail with "the server has asked for the client to provide credentials"), with
   `edh_cluster_ids = []`. Terraform, Helm and `kubectl` must reach the cluster API: from inside the VPC with a
   private endpoint, or through a public endpoint limited to the administrators' addresses for the setup.
3. `terraform -chdir=edh-on-aws/eks apply -var-file=<cluster>.tfvars`, with the catalog's profiles from
   `terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles` (`catalog_profiles_json`). It writes
   `/<project_name>/edh/eks/<cluster>` with `ready = true`.
4. The cluster's own root again with `edh_cluster_ids = ["<cluster_id>"]`: it sets EDH's visibility tag only once the
   front door's metadata is ready.

Then the team runs `pai edh init --refresh`, which records the front door in `edh.eks`. For the EDH portal's image
list, the Foundation tags the PAI ECR repositories with `edh_cluster_ids` (`foundation/infra`). Teardown runs in
reverse, tag off first. Kill switch: `quota = { gpus = 0 }`. Engineers' read access to the job namespace
(`kubectl get`, `describe`, `logs`) goes through `viewer_principal_arns` (roles only). Accepted residuals: every EDH
user of the namespace shares one job role and can run any code of an allowed image under it, and EDH logs the
environment values of every job, so they are never secrets.

## The portal URL and the certificate pin

`pai edh init` writes the portal URL that EDH records and, with `--tls-pin-from-acm <arn>`, the pin of EDH's default
self-signed certificate, read from AWS Certificate Manager (SigV4, needs `acm:GetCertificate`). With the team's `edh`
block in its fork, engineers need only `pai edh login --user <name>`. The pin can also be printed on its own:

```bash
pai edh admin tls-pin --from-acm arn:aws:acm:<region>:111122223333:certificate/<id>
```

On PAI desktops, the desktop setup writes the team's EDH settings into `/etc/pai/config.json` (from the site file),
so `pai edh login` works there without any other configuration. When you replace the portal certificate, run
`pai edh init` again (and render the desktop documents again); with a trusted certificate, the pin is no longer
needed.

## Users

| Task | Command (EDH admin token) | Notes |
|---|---|---|
| Add one user | `pai edh admin user add alice --email alice@example.com` | Random 20-character password, delivered once on your terminal; group `pai-users` |
| Add a team | `pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv` | CSV columns `user,email,first_name,last_name,sudo,groups`; the passwords go into that new owner-only file: hand each line to its user, then delete the file |
| New password | `pai edh admin user reset-password alice` | Delivered once, like `add` |
| List users | `pai edh admin user list` | User names only |
| Offboard | `pai edh admin user remove alice` | Revokes the user's API tokens, deletes the account (EDH keeps the home directory as a backup) and the user's token secret in Secrets Manager |

Before you remove a user, archive what the team needs from their home directory and delete their desktops in the
portal. Also remove the user from the Batch allow-list overlay (`OP-C5`) and from `batch_allowed_users` in
`edh-on-aws/infra`: the allow-list matches user names, so a later account with the same name would inherit access.
On a cluster connected to an existing Active Directory or OpenLDAP, the directory's owner creates and removes the
accounts there, and you revoke their tokens on EDH's token audit page first.

## The guardrail

EDH's controller role may stop, terminate and modify instances, re-tag resources and cancel capacity reservations
across the whole account, not only in the EDH VPC. The PAI guardrail is a deny-only policy keyed on
`pai:protected=true`; it allows nothing, so attaching it never widens an EDH role.

- Attach it to EDH's controller role (`OP-I1`, required in every topology). Also attach it to EDH's roles with fixed
  names and account-wide EC2 or capacity rights (`<cluster_id>-DcvPlacementRole`, `<cluster_id>-CapacityExecutorRole`,
  `<cluster_id>-VdiPoolReconcilerRole`) and to any role named in `guardrail_extra_role_names`, such as the role of
  EDH's Spot interruption capture function, which may deregister images account-wide.
- It denies deregistering and disabling `pai:protected` images and deleting their snapshots, so PAI desktop images
  stay out of reach of EDH's image clean-up.
- It denies launches into `pai:protected` capacity reservations, except into reservations that also carry
  `pai:capacity-use=edh-desktops`: those back reserved desktops. Cancelling, modifying and re-tagging stay denied for
  every `pai:protected` reservation.
- PAI never edits an attached policy. A content change creates a new revision; the next bundle attaches it next to
  the old one, and after verification `terraform apply -var detach_superseded=true` in `edh-on-aws/operator`
  detaches the old one. The desktop read policy follows the same rule (`retained_desktop_read_revisions`).
- `pai edh doctor --aws` simulates `ec2:StopInstances`, `ec2:TerminateInstances` and `ec2:CancelCapacityReservation`
  on a `pai:protected` resource for the controller role, plus a control case that must stay allowed.

## Capacity reservations for reserved desktops

Reserved desktops are optional (none by default). They launch into On-Demand Capacity Reservations that the PAI
administrator creates and owns, which are **targeted** and tagged `pai:protected=true` (the guardrail protects them
from cancellation) **and** `pai:capacity-use=edh-desktops` (the guardrail lets EDH launch desktops into them).
`edh-on-aws/infra` creates such reservations (`capacity_reservations`) or tags the ones the PAI administrator created
(`existing_capacity_reservation_ids`; the plan refuses reservations that EDH created), and
`terraform output reserved_desktop_settings` prints the `edh.reserved` block for engineers. A reservation is billed
around the clock, used or not, and any EDH user can name it by its id: keep the reserved desktops at or below its
instance count, set its end date, and plan the next one before it ends. Before the end date, do one of these:

- extend the reservation (`aws ec2 modify-capacity-reservation --capacity-reservation-id <id> --end-date <date>`, or
  `capacity_reservations` in `edh-on-aws/infra` for reservations it created);
- have someone with EC2 rights set each stopped pinned desktop to `open`: `aws ec2
  modify-instance-capacity-reservation-attributes --instance-id <id> --capacity-reservation-specification
  CapacityReservationPreference=open`;
- delete the desktops and create them again without `--availability reserved` (the home directory stays).

## VPC Block Public Access

Some accounts turn on VPC Block Public Access for a whole Region. Then the internet-facing load balancers in the EDH
VPC (portal and DCV gateway) cannot be reached, and connections time out.

- `pai edh doctor --aws` (`network.bpa`) shows the mode (`block-ingress` or `block-bidirectional`) and every exposed
  subnet without an exclusion.
- The EDH administrator adds an `allow-bidirectional` exclusion per listed subnet (step `OP-N10`, from
  `vpc_bpa_subnet_exclusions`). In `block-bidirectional` mode, NAT gateway subnets also need `allow-egress`.
- Exclude subnets, never the whole VPC, and never the PAI subnets: they are private and need no exclusion.
- Where exclusions are not allowed, engineers connect privately: VPN, AWS Direct Connect, or Session Manager port
  forwarding to EDH's controller.

## Software lifecycle

| Event | What to do |
|---|---|
| A new PAI desktop software release (stages, pins, add-ons) | PAI administrator: render the documents again from the site file, apply `edh-on-aws/infra` (the runtime library first, then the documents, then the settings parameter), then delete the retired document versions. Engineers run `pai edh desktop install` again: only changed stages re-run |
| A new catalog entry or image version | PAI administrator: `pai edh catalog compile --check` in CI, `pai edh admin catalog images --build --write-lock`, then apply `edh-on-aws/infra` (and `edh-on-aws/eks` for EKS profiles), then `pai edh init --refresh` |
| New PAI desktop image (optional) | PAI maintainer: `pai edh image bake --execute --yes`; test the candidate stack (`pai edh desktop install <desktop> --smoke --accept-eula`); EDH admin: `pai edh admin stack rollover --ami <new> --execute` (N-1 stays as the rollback), or `pai edh admin stack create --from-image <new> --yes` |
| A promoted image misbehaves | EDH admin: `pai edh admin stack rollover --rollback --execute`. Existing desktops keep their image |
| New PAI release for the shared environments | PAI maintainer: `pai edh env sync` on each platform; `--prune` keeps the newest two |
| New PAI container image | PAI maintainer: push it to its PAI ECR repository; users run `pai edh container pull <image>:<tag>` (pinned by digest) |

## EDH upgrades (blue/green)

EDH upgrades by installing a new cluster and removing the old one. For PAI that means:

1. Install the new cluster into the same VPC, then at once remove the PAI CIDR from the new cluster's
   `<new-id>-VPC-IP_V4` prefix list, because the installer adds every CIDR of the VPC (`OP-U1`), and attach the
   existing guardrail to the new controller role.
2. PAI administrator: point PAI at the new cluster (`OP-U3`): set `edh_cluster_id`, render the desktop documents for
   the new cluster id, apply and render a new bundle; each team runs `pai edh init --cluster-id <new-id> --refresh`.
3. Apply the new bundle (attachments, project, overlays), re-bake optional images for the new cluster, re-apply the
   EKS front doors with the new cluster id, and tell users to sign in again with `pai edh login`.
4. Before removing the old cluster, detach the PAI policies from its roles (`OP-U2`). If the old cluster's installer
   created the VPC, do not run its plain uninstaller while PAI is deployed: remove PAI first, or hand the VPC over.

## Teardown

Remove PAI before EDH. Users delete their desktops first, and the PAI administrator removes PAI compute that has
network interfaces in the PAI subnets. For each EKS front door: the cluster root with `edh_cluster_ids = []` first,
then `terraform destroy` in `edh-on-aws/eks`. Then:

| Step | Who | What |
|---|---|---|
| `OP-T1` | EDH administrator | Remove the PAI catalog objects and overlays; offboard the PAI users |
| `OP-T2` | EDH administrator | Detach the PAI policies from EDH's roles (`OP-I4`, `OP-I3`, `OP-I2`), the guardrail last (`OP-I1`) |
| `OP-T3` | PAI administrator | Destroy `edh-on-aws/infra` (PAI subnets, route tables, policies, documents, reservations, budgets). IAM refuses to delete a policy that is still attached, so this fails until `OP-T2` is done, which is intended |
| `OP-T4` | EDH administrator | Remove the network changes of the setup (`terraform destroy` in `edh-on-aws/operator`): S3 endpoint, client entries, then the CIDR association |
| `OP-T5` | EDH administrator | Remove the VPC Block Public Access exclusions of `OP-N10` that EDH no longer needs |
