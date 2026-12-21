# EDH integration for the Physical AI Toolchain (Preview)

> **Status: Preview.** This component is built and tested on the `feature/edh-integration` branch. The
> [validation status](#validation-status) table records exactly what has been tested, and how.

`edh-on-aws` is an **optional** component. It lets teams who use this toolchain work on an existing
[Engineering Development Hub](https://github.com/awslabs/engineering-development-hub) (EDH) cluster in the same AWS
account and Region. EDH is an open-source engineering portal that runs in your own account: remote GPU desktops
(Amazon DCV), directory logins, container front doors to AWS Batch and Amazon EKS, shared storage and budgets. PAI uses
EDH for GPU desktops and for its container front doors only (no EDH HPC queues, no EDH Workflows).

With this component:

- **Every engineer gets a private GPU desktop**, created with one command and reached through EDH's gateway over
  HTTPS. There is no shared login and no public IP address on the desktop.
- **Users serve themselves.** After a one-time setup by whoever installs EDH and PAI, engineers create, start, share
  and delete their desktops themselves, on EDH's default Ubuntu 24.04 x86_64 stack, whose default profile already
  allows the `g6e` and `g7` GPU families, and install the PAI software on them with `pai edh desktop install`:
  PAI-owned SSM Command documents with ordered, revision-tracked stages, sent with the engineer's own AWS identity.
  EDH's bootstrap always installs the NVIDIA driver; PAI never does.
- **Getting access takes two commands.** An EDH administrator creates the account, the engineer signs in once, and
  the CLI keeps and renews a narrowly scoped token from then on. Passwords are never stored.
- **Training runs through EDH** from a catalog of reviewed jobs: `pai edh run <entry>` submits to PAI's AWS Batch
  compute (the Batch front door) or a PAI EKS cluster (the EKS front door), or runs the same image on the desktop's
  GPU (`--local`). Every run gets a record, logs and outputs; EDH records the signed-in user as the owner of every
  job, so teammates without AWS access can train too.
- **Software stays versioned.** Desktop documents carry a release and per-stage revisions; optional desktop images
  are baked on a temporary EDH desktop and promoted with a rollback slot; PAI containers from Amazon ECR run on the
  desktops with rootless Podman and the NVIDIA Container Toolkit; catalog images are locked by digest.
- **No EDH code changes.** PAI never writes resources that EDH owns. It renders the changes it needs on EDH's side,
  whoever installs EDH and PAI applies them once with their own admin rights (the one-time setup), and
  `pai edh admin bundle verify --aws` and `pai edh doctor` check every one of them.

Contents: [Architecture](#architecture) · [Requirements](#requirements) · [Quick start](#quick-start) · [Configuration](#configuration) ·
[Credentials](#credentials) · [TLS and certificate pinning](#tls-and-certificate-pinning) ·
[GPU desktops: stacks, sizes and availability](#gpu-desktops-stacks-sizes-and-availability) ·
[PAI software on desktops](#pai-software-on-desktops) · [Training through EDH](#training-through-edh) ·
[Software package management](#software-package-management) · [One-time setup](#one-time-setup) ·
[Checking everything: `pai edh doctor`](#checking-everything-pai-edh-doctor) · [Troubleshooting](#troubleshooting) ·
[Validation status](#validation-status)

Guides: [adoption](docs/adoption.md) (a new team, end to end, without an operator) · [onboarding](docs/onboarding.md)
(new users and the people who add them) · [user guide](docs/user-guide.md) (engineers) ·
[Run PAI training through EDH](docs/training-jobs.md) (the developer guide for jobs) ·
[bring your own job into the catalog](docs/catalog-onboarding.md) (a team overlay, end to end) ·
[workflows](docs/workflows.md) (what you can do, as diagrams with their live-test status) ·
[all commands](docs/commands.md) (the `pai edh tree` of every command) ·
[End-to-end example: a UR3 arm with GR00T](docs/example-ur3-arm.md) (from recorded demonstrations to a fine-tuned
policy through EDH) · [one-time setup guide](docs/one-time-setup.md) (whoever installs EDH and PAI).

## Architecture

The three diagrams show how the Physical AI Toolchain (PAI) uses an existing EDH cluster in the same AWS account and Region: Figure 1 is the overview, and Figures 2 and 3 zoom into GPU desktops and training jobs. In each diagram, the EDH-owned and PAI-owned boxes show who owns what, the numbered circles match the numbered steps on the right, arrows point from the caller to what it calls, and arrow labels name the identity or permission behind the call.

<p align="center">
  <img src="docs/images/architecture-overview.png" alt="Overview diagram in one AWS account and Region: engineers, the DCV client and the installer on the left; a column for the engineer's own AWS identity with Systems Manager Run Command; an EDH-owned box with the portal load balancer, the controller, the DCV connection proxy and the GPU desktops; and a PAI-owned box with AWS Batch, Amazon EKS, the job catalog, Amazon S3, Amazon ECR, Amazon CloudWatch and AWS Budgets. EDH's controller role calls into PAI, and the one-time setup runs along the bottom." width="1200"/>
</p>

**Figure 1. Overview: what EDH owns and what PAI owns.** EDH owns the portal with its controller, the DCV connection proxy, and the GPU desktops with their NVIDIA GRID driver; PAI owns the AWS Batch compute, an optional Amazon EKS cluster, the job catalog, the images in Amazon ECR, the data in Amazon S3, the install and AWS Batch job logs, and the desktop budget. Engineers use their EDH account for desktops and training jobs and their own AWS identity to install the PAI software through AWS Systems Manager Run Command, and the three arrows from EDH into PAI are calls by EDH's controller role: the budget check before a new desktop, AWS Batch jobs under PAI's submit policy, and Amazon EKS jobs through PAI's access entry. Whoever installs EDH and PAI does the one-time setup shown along the bottom, adding a PAI address range to EDH's network and attaching PAI's policies to EDH's roles; apart from this setup, PAI's Terraform changes nothing that EDH owns, and afterwards engineers serve themselves.

<p align="center">
  <img src="docs/images/architecture-gpu-desktops.png" alt="Diagram of a GPU desktop: engineers reach EDH's portal load balancer and controller, which launches the desktop in the EDH-owned box. The DCV client connects through EDH's DCV connection proxy to the DCV server, and the pai edh command line calls Systems Manager Run Command, which reaches the desktop's Systems Manager Agent; the agent runs PAI's install stages for Isaac Sim, Isaac Lab and rootless Podman next to EDH's NVIDIA GRID driver. The PAI-owned box on the right holds an optional desktop image, Amazon S3, Amazon CloudWatch and Amazon ECR." width="1200"/>
</p>

**Figure 2. GPU desktops: EDH runs them, PAI adds the software.** Engineers create a private GPU desktop in the EDH portal or with `pai edh desktop create`; it runs EDH's Ubuntu 24.04 software stack on a G6e or G7 instance, EDH's bootstrap sets up the NVIDIA GRID driver and the AWS Systems Manager Agent, and the DCV client connects through EDH's DCV connection proxy. With their own AWS identity, engineers then run `pai edh desktop install`, which sends PAI's setup document to the agent through AWS Systems Manager Run Command, never through Amazon EC2 user data; the document checks EDH's driver without replacing it and installs NVIDIA Isaac Sim, NVIDIA Isaac Lab, rootless Podman for PAI containers and the `pai` command-line tool in stages that a re-run skips when unchanged. PAI's install policy allows only PAI's documents on this EDH cluster's desktops, and a team can limit it to each engineer's own desktops; EDH's shared desktop role writes the install output to Amazon CloudWatch, and a read-only PAI policy lets it pull PAI images from Amazon ECR.

<p align="center">
  <img src="docs/images/architecture-training-jobs.png" alt="Diagram of training jobs: engineers reach EDH's portal load balancer and controller in the EDH-owned box. The controller role submits jobs to PAI's AWS Batch queues and to the edh-jobs namespace on Amazon EKS, which admission policies guard; jobs run on PAI's GPU compute and write to Amazon S3. The PAI-owned box also holds the job catalog, Parameter Store, Amazon ECR and Amazon CloudWatch." width="1200"/>
</p>

**Figure 3. Training jobs: EDH submits them, PAI runs them.** Engineers need only their EDH sign-in to launch training and evaluation jobs from PAI's reviewed job catalog, in the EDH portal or with `pai edh run`, and EDH records the signed-in engineer as the owner of every job. EDH's controller role submits to PAI's AWS Batch queues under a tag-based submit policy that the one-time setup attaches, and to PAI's optional Amazon EKS cluster through an access entry whose Kubernetes group may manage only jobs in one namespace, where admission policies give each job its GPU shape and refuse every other job. Each AWS Batch job runs with its catalog entry's job role and each Amazon EKS job with one shared role for the namespace; jobs run PAI images from Amazon ECR, pinned by digest, and write their outputs and run records, including logs, to Amazon S3, while Amazon CloudWatch also keeps the AWS Batch job logs.

## How it fits together

| Part | What it does | Who runs it |
|---|---|---|
| [`infra/`](infra/) (Terraform) | Reads the EDH cluster's settings (read only) and creates PAI-owned resources only: PAI subnets in a network range that the one-time setup adds to EDH's VPC, the guardrail, the PAI desktop software (SSM documents, log group, settings parameter, unattached policies), the Batch front door (one queue per PAI Batch component, the catalog's job definitions and job roles, the run-records bucket, the stable submit policy), optional targeted capacity reservations, budgets. Renders the one-time setup. | PAI administrator |
| One-time setup (the bundle) | A runbook plus a JSON list of numbered steps (`OP-*`) with exact values, commands, checks and rollbacks; each step is required or optional. | Whoever installs EDH and PAI, with admin rights, once |
| [`operator/`](operator/) (Terraform) | Applies the AWS-resource steps of the one-time setup (network range, policy attachments, client prefix-list entries) with the installer's own credentials and state. | Whoever installs EDH and PAI |
| [`desktop/`](desktop/) | The sources of the PAI desktop SSM documents (setup stages, add-ons, status, cancel, logs, the image documents) and their renderer; [README](desktop/README.md) | PAI maintainers; the PAI administrator renders them from a site file |
| [`catalog/`](catalog/) | The training-job catalog: entries, pipelines, schemas and the compiled lock that Terraform and the CLI read ([README](catalog/README.md)) | PAI maintainers; teams add overlays |
| [`catalog/job-layer/`](catalog/job-layer/) | The run contract (`pai-run`): a POSIX `sh` shim and a standard-library Python wrapper that `pai edh admin catalog images` appends to catalog images. Every launch path (CLI, portal, pipeline, local) gets a run record, status, redacted logs, failure outputs and a soft deadline ([README](catalog/job-layer/README.md)) | PAI administrator |
| [`eks/`](eks/) and [`modules/eks-front-door/`](modules/eks-front-door/) (Terraform) | The EKS front door, one state per exposed PAI EKS cluster: EDH's access entry without access policy, the `edh-jobs` namespace with a least-privilege Role, quota, limits, a NetworkPolicy, a Pod Identity job role and native admission policies that complete EDH's Job | PAI administrator |
| [`modules/catalog-iam/`](modules/catalog-iam/) | The job-role policies of catalog entries, from the lock's scopes and kinds | Used by `infra/` |
| `pai edh` commands | Team settings (`init`), sign-in and tokens, desktops and their software, sharing, the catalog and runs, the Batch and EKS front doors, pipelines, images, containers, environments, administrator commands, and `doctor` | Engineers; PAI maintainers; EDH administrators for `admin` |
| Guardrail | A deny-only IAM policy keyed on the `pai:protected` tag. It stops EDH's account-wide roles from stopping, changing or deleting PAI resources, and lets EDH launch reserved desktops only into reservations tagged `pai:capacity-use=edh-desktops`. PAI deploys nothing into EDH's network until it is attached. | Attached in the one-time setup; PAI verifies it |
| [`images/`](images/), [`containers/`](containers/), [`env/`](env/) | The desktop image recipe, the read-only ECR policy for desktop containers, and the shared `/apps` environments | PAI maintainers; the one-time setup attaches the ECR policy |

## Requirements

| Requirement | Why | Checked by |
|---|---|---|
| EDH **26.11.x** (tested with 26.11.0) in the same AWS account and Region as PAI | Scoped API tokens, the password exchange for a token, the container front doors and the stack rules this component relies on | `pai edh doctor` (`edh.version`; with `--aws` also `edh.account-region`) |
| DCV high scale on (the installer default) | The DCV gateway on port 443 that `pai edh desktop connect` uses | `pai edh doctor --aws` (`edh.high-scale`) |
| Someone with admin rights on EDH and on the AWS account, for the one-time setup | Everything EDH owns changes only through them; there is no ongoing operator role | `pai edh admin bundle verify --aws`, `pai edh doctor --aws` |
| A cluster used only by teams who trust each other | EDH's shared file systems and project model | Decision of the team |
| Your network may reach EDH's portal and DCV gateway | EDH admits only the client networks on its allow-list | `pai edh doctor` (`net.reach`); with `--aws` also VPC Block Public Access (`network.bpa`) |
| Python 3.10 or later and this repository (`pip install -e .`), or `module load pai` on an EDH desktop | The `pai` CLI (PyYAML for `pai edh catalog compile`) | — |
| The Amazon DCV client (optional; the portal works in a browser) | Native desktop sessions | — |
| Your own AWS identity (optional for engineers) | Installing the PAI desktop software (IAM Identity Center with the PAI desktop user policy), the Secrets Manager token store, `pai edh init`, prices from the AWS Price List API, the reserved desktops' seat use, run logs and artifacts, and `doctor --aws`. Engineers without AWS access use the OS keychain, EDH's pricing endpoint and the front doors | `pai edh doctor --aws` (`aws.identity`) |
| For the EKS front door: a PAI EKS cluster with Kubernetes 1.36 or later and a private API endpoint | Native admission policies complete EDH's Job | `pai edh doctor --aws` (`eks.cluster:<name>`) |

IAM Identity Center is optional. Without it, desktops have no per-user AWS identity: training from a desktop goes
through the front doors, which need only the EDH sign-in, and the desktop software is installed by someone who has
an AWS identity with the PAI desktop user policy.

## Quick start

### New engineer: two commands

An EDH administrator (for example whoever did the one-time setup) creates the account. The command prints a random
initial password once (in scripts and for many users it writes it into a new owner-only file with `--password-file`
instead; it is never stored) and the next steps for the new user, which contain no secret:

```bash
pai edh admin user add alice --email alice@example.com
```

The engineer changes the initial password at the first portal sign-in, then signs in once with the command from the
next steps, in a clone of this repository (`pip install -e .`):

```bash
pai edh login --user alice --endpoint https://edh.example.com --cluster-id edh-team1 --tls-pin <sha256>
```

`login` asks for the password, exchanges it for a scoped API token in one call, stores the token, forgets the
password, and remembers the user, portal, cluster and pin, so a later sign-in is just `pai edh login`. When the
team's settings are in the team's fork (`pai edh init`), `pai edh login --user alice` is enough. `--tls-pin` is needed
only while the portal uses EDH's default self-signed certificate. On a PAI desktop, the desktop setup writes the
team's EDH settings into `/etc/pai/config.json`, so `pai edh login` needs nothing else there. Then, with no further
settings:

```bash
pai edh doctor                             # read-only check of everything you need
pai edh desktop create isaac01 --install   # a GPU desktop (workday availability) with the PAI software
pai edh desktop connect isaac01            # opens it in the Amazon DCV client
pai edh catalog                            # the training jobs you can run here
pai edh run gpu-check --watch              # a first job through EDH
```

`desktop create` picks the software stack by itself: the one PAI GPU stack your projects allow for the instance type,
else EDH's default Ubuntu 24.04 x86_64 stack. `--install` needs your own AWS identity; without it, create the desktop
without `--install`. Teams add many users at once with
`pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv`, and offboard with
`pai edh admin user remove alice`. The complete flow, including SSO clusters and first sign-in, is in
[docs/onboarding.md](docs/onboarding.md).

Live-test status: `pai edh login`, `pai edh doctor`, `pai edh catalog` and `pai edh run gpu-check --watch` ran on a
live cluster. Not yet tested live: `pai edh admin user add` and `remove`, `pai edh desktop create` and
`pai edh desktop connect` (the test desktop was created in the EDH portal). The [validation status](#validation-status)
has the details.

### One-time setup: whoever installs EDH and PAI

1. **Once per team: the team's settings.** `pai edh init --cluster-id <cluster_id>` (add
   `--tls-pin-from-acm <certificate-arn>` while the portal uses EDH's default certificate, and
   `--project <desktop_project>`). It reads EDH's own record read-only, shows the change as a diff and writes the
   `edh` block of `config.json`, which the team commits to its own fork. Then `pai edh doctor --aws`.
2. **PAI administrator, desktop software:** copy [`desktop/site.example.json`](desktop/site.example.json) to a file
   outside the repository, set `document_prefix` to `<project_name>-<environment>-edh-<cluster_id>-desktop-` and
   `settings_parameter` to `/<project_name>/edh/desktop-software`, fill in the rest, and render:
   `python3 -I edh-on-aws/desktop/render.py --site <site file>`.
3. **PAI administrator:** copy [`infra/terraform.tfvars.example`](infra/terraform.tfvars.example) to `terraform.tfvars`,
   fill it in (`enable_desktop_software`, `enable_batch_front_door` and the other parts you use), and apply
   `edh-on-aws/infra`. `pai edh admin bundle render` writes the one-time setup to `edh-on-aws/infra/build/` (ignored by
   Git: it holds account-specific values).
4. **EDH and account administrator (the same person, or two):** apply the required steps: the AWS-resource steps
   with [`operator/`](operator/), the account steps (the PAI desktop user policy on the engineers' permission set),
   and the EDH configuration steps in the EDH portal or with `pai edh admin ...` under an EDH admin's own 8-hour
   token. Optional steps (PAI images and stacks, hardening) may stay undone.
5. **PAI administrator:** check with `pai edh admin bundle verify --aws`, apply `edh-on-aws/infra` again (it creates the
   PAI subnets and, once the guardrail is attached, releases them to the Foundation), deploy the PAI components and
   build their images, lock the images with
   `pai edh admin catalog images <entry_ids> --project-name <project_name> --build --write-lock` and apply
   `edh-on-aws/infra` once more for the catalog job definitions, then `pai edh init --refresh` (the deployment's team
   blocks) and `pai edh doctor --aws`.
6. **Optional:** the EKS front door per cluster ([EKS front door](#eks-front-door)), the shared environments
   (`pai edh env sync`), a PAI GPU stack, and a PAI desktop image: a PAI maintainer may bake one with
   `pai edh image bake --execute` ([images/pai-isaacsim6/README.md](images/pai-isaacsim6/README.md)).
7. **Everyone else:** the two commands above.

Live-test status: steps 2 and 3, the AWS-resource steps of step 4 (applied with `operator/`) and step 5 ran on a live
test cluster, apart from `pai edh admin bundle verify --aws` and `pai edh init --refresh`. Not yet tested live: step 1
(`pai edh init`), `pai edh admin bundle render` (in the test, `edh-on-aws/infra` wrote the setup files itself), the
account and EDH configuration steps of step 4, and step 6.

The [adoption guide](docs/adoption.md) walks a new team through every phase with owner, command, check and what to do
when a step fails; the [one-time setup guide](docs/one-time-setup.md) lists the steps in order.

## Configuration

Settings come from the `edh` block of [`config.json`](../config.json), from environment variables, from what
`pai edh login` remembers, and on a PAI desktop from the system layer `/etc/pai/config.json`. Command-line flags win
over environment variables, which win over `config.json`, which wins over what the last login on this computer
remembered (cluster id, portal, user and certificate pin, from an owner-only state file), which wins over the system
layer. The system layer counts only when the file and its folder belong to root and nobody else can write them, only
for its own cluster and portal, and only with the keys `clusterId`, `endpoint`, `tlsPinSha256`, `caBundle` and
`region`.

In this repository the `edh` block holds non-identifying defaults only.
`pai edh init --cluster-id <cluster_id> [--tls-pin-from-acm <arn> | --tls-pin-sha256 <sha256> | --ca-bundle <file>]`
writes a team's values once: cluster, portal, Region, certificate trust, and EDH's VPC and desktop subnets with AZ IDs,
read-only from EDH's SSM parameters; `pai edh init --refresh` also writes the PAI deployment's team blocks (`batch`,
`runs`, `catalog`, `eks`) from PAI-owned SSM parameters. Use `--dry-run` to see the diff first. Commit these values
to your team's own fork only, never to a public repository; user names and AWS profiles never go into the file.

| Key (`edh.`) | Committed default | Meaning | Environment override |
|---|---|---|---|
| `clusterId` | empty | EDH cluster id (`edh-` plus 1 to 11 letters or digits); written by `pai edh init` | `PAI_EDH_CLUSTER` |
| `endpoint` | empty | Portal base URL, `https://host[:port]` only; written by `pai edh init` (the name EDH records) | `PAI_EDH_ENDPOINT` |
| `user` | empty | Your EDH user name (personal: keep it in the environment or what `login` remembers) | `PAI_EDH_USER` |
| `caBundle` | empty | PEM file of the CA that issued the portal certificate; a relative path is relative to the folder of `config.json` | `PAI_EDH_CA_BUNDLE` |
| `tlsPinSha256` | empty | SHA-256 of the portal certificate (see [TLS](#tls-and-certificate-pinning)) | `PAI_EDH_TLS_PIN_SHA256` |
| `tlsCertAcmArn` | empty | The ACM certificate the pin was read from; written by `pai edh init` (informational) | — |
| `region` | empty (then `AWS_DEFAULT_REGION`, then `aws.region`, then your AWS profile's Region; never guessed) | AWS Region of EDH, where your token secret is kept; written by `pai edh init` | — |
| `version` | empty | The EDH release `pai edh init` found (informational; `pai edh doctor` warns after an upgrade) | — |
| `vpcId` | empty | EDH's VPC, written by `pai edh init` (informational) | — |
| `desktopSubnets` | empty | EDH's private subnets with their AZ name and AZ ID, written by `pai edh init` | — |
| `awsProfile` | empty (default credential chain) | AWS profile for Secrets Manager, prices, installs and `doctor --aws` (personal: not written by `init`) | — |
| `tokenSecretId` | empty (`physical-ai/edh/<cluster_id>/<user>`) | Secrets Manager secret of your token | — |
| `tokenSecretKmsKeyId` | empty (the AWS managed key) | KMS key (id, alias or ARN) that a new token secret is encrypted with | — |
| `availabilityDefault` | `workday` | `workday`, `on-demand` or `reserved` | — |
| `workdayWindow` | `08:00-19:00` | Monday to Friday window, in `scheduleTimezone` | — |
| `scheduleTimezone` | `UTC` | EDH's schedule time zone (UTC unless an EDH administrator changed it) | — |
| `softwareStackId` | empty: the one stack your projects allow for the instance type; else the one PAI GPU stack; else EDH's default Ubuntu 24.04 x86_64 stack | EDH software stack id or name for new desktops | — |
| `instanceType` | `g6e.4xlarge` | Default desktop type; must be in the stack's profile | — |
| `fallbackInstanceTypes` | `["g6e.8xlarge"]` | Capacity fallback order, each in the same profile | — |
| `project` | `pai` | EDH project desktops are billed to (`pai edh init --project` writes the team's) | — |
| `reserved` | `{}` | `capacityReservationId`, `subnetId`, `instanceType`, `endsAt` for the reserved option (from `terraform output reserved_desktop_settings`) | — |
| `batch` | `{}` | Batch front door: `defaultQueue`, `namePrefix`, `logGroup` (`pai edh init --refresh`) | — |
| `runs` | absent | Run records and outputs: `recordsBucket`, `outputsBucket`, `modelsBucket` (`pai edh init --refresh`), `outputsExpireDays` (14), `localDir` (`~/pai-runs`) | — |
| `catalog` | absent | The job catalog: `lock` (relative to the folder of `config.json`), `overlays`, `required` (entries `doctor` must find ready), `skipped` (`pai edh init --refresh`), `project` (the PAI project name, default `physical-ai`) | `PAI_EDH_CATALOG_LOCK`, `PAI_EDH_CATALOG_OVERLAYS` |
| `eks` | absent | The team's EKS front doors: clusters, namespace, pools, limits and profiles (`pai edh init --refresh`; no role ARN) | — |
| `desktopInstallDiskGb` | absent (200) | Root volume of `pai edh desktop create --install` without `--disk` | — |
| `desktopSoftwareParameter` | absent (`/physical-ai/edh/desktop-software`) | The settings parameter of the PAI desktop documents; `/<project_name>/edh/desktop-software` for another project | `PAI_EDH_DESKTOP_SOFTWARE_PARAMETER` |
| `imageBakeProject` | absent (the project the image documents accept, else `pai-image-bake`) | EDH project of `pai edh image bake` builders | — |

Other variables: `PAI_EDH_TOKEN` with `PAI_EDH_USER` (a token for CI, never stored), `PAI_EDH_STATE_DIR` (where the
CLI keeps its state), `PAI_EDH_OUTPUT=json` (JSON output for every command). No setting or variable turns TLS
verification off.

Set a personal value for your checkout with `pai config set edh.availabilityDefault on-demand`, and check the result
with `pai edh doctor` (`cfg.team` shows the team settings; with `--aws`, `edh.team` compares them with EDH's record).

## Credentials

| Credential | How you get it | Where it lives | Lifetime |
|---|---|---|---|
| Your EDH password | From an EDH administrator, once; change it at the first portal sign-in | Only in your head: the CLI reads it with a hidden prompt, sends it once over verified TLS and forgets it | Directory policy |
| Your EDH API token (`edh_...`) | `pai edh login` | The first store that works: AWS Secrets Manager (`physical-ai/edh/<cluster_id>/<user>`, when you have AWS credentials), else the OS keychain (macOS Keychain, Linux Secret Service), else an owner-only file | 30 days, renewed automatically while you use the CLI |
| A CI token | Created on the portal page **My API Tokens** with the scope that `pai edh token scope` prints | `PAI_EDH_TOKEN` and `PAI_EDH_USER` in the CI secret store; never written by the CLI | Set by its issuer |
| An EDH administrator's token | `pai edh login --user <admin> --role operator` | OS keychain or owner-only file of its own, never Secrets Manager or CI; it never replaces the administrator's regular token | 8 hours, not renewable |
| Your AWS credentials (optional) | Your usual AWS sign-in (default credential chain, SigV4) | Unchanged | Unchanged |

Rules the CLI enforces:

- The token's scope lists exact API paths only, the ones the CLI uses (`pai edh token scope` prints it). It cannot
  create further tokens and cannot reach EDH's admin API. `pai edh doctor` checks that your token covers every command.
- Tokens are never printed, logged or written to `config.json`, Terraform state or command output. `pai edh whoami`
  and `pai edh token list` show a hint and the expiry only.
- Every desktop and job belongs to the signed-in user: EDH takes the owner from the token, and the CLI never sends an
  owner field.
- `pai edh logout` revokes the token on EDH and deletes it. A new `login` revokes the previous CLI token.
- Offboarding: `pai edh admin user remove <user>` revokes the user's tokens, deletes the account and the secrets PAI
  stored for the user.
- Users who sign in to EDH with SSO or MFA create the token on **My API Tokens** and run
  `pai edh login --token-stdin`.

## TLS and certificate pinning

The CLI verifies TLS on every connection, before it sends a single byte of a request. There is no switch that turns
verification off. Choose one of three trust modes:

| Mode | When | Setting |
|---|---|---|
| System trust store | The portal has a certificate from a public or company CA for its DNS name (recommended) | nothing |
| CA bundle | The portal's certificate comes from a private CA | `edh.caBundle` (or `PAI_EDH_CA_BUNDLE`) |
| Certificate pin | The portal still uses EDH's default self-signed certificate | `edh.tlsPinSha256` (or `PAI_EDH_TLS_PIN_SHA256`) |

EDH's installer imports its certificate into AWS Certificate Manager. `pai edh init --tls-pin-from-acm <arn>` reads
the pin from there over SigV4 and writes it into the team's settings; `pai edh admin tls-pin --from-acm <arn>`
prints it, for example for sign-in instructions (the output of `pai edh admin user add` includes it, and
`pai edh env sync` writes it into the shared configuration on EDH desktops):

```bash
pai edh admin tls-pin --from-acm arn:aws:acm:<region>:111122223333:certificate/<id>
```

A pin matches exactly one certificate: when an EDH administrator replaces the portal certificate, the team runs
`pai edh init` again and users sign in again. `pai edh doctor` checks the pin (`tls.verify`) and warns 30 days
before the certificate expires. When the certificate does not match, nothing is sent and no command shows the
fingerprint of the certificate that the server presented: read the current pin out of band, from ACM, never from the
connection.

The DCV gateway has a certificate of its own: EDH's DCV load balancer passes TLS through to the gateway, so neither the
portal pin nor the portal certificate covers it, and EDH publishes no reference fingerprint for it. `pai edh desktop
connect` opens sessions with the certificate policy `ask-user` by default, so the DCV client never accepts an untrusted
gateway certificate silently; give the gateway a certificate that your users' DCV clients trust, and connect with
`--cert-policy strict`, which refuses any other.

## GPU desktops: stacks, sizes and availability

**Software stacks.** Without a setting, `pai edh desktop create` takes the one stack your EDH projects allow for the
instance type; with several, the one PAI GPU stack (named `pai-*`, Ubuntu 24.04 x86_64, not an image-test
candidate); without a PAI GPU stack, EDH's default Ubuntu 24.04 x86_64 stack. With several PAI GPU stacks it lists
them and asks for `--stack` (`pai config set edh.softwareStackId <id>` sets a default). GPU stacks are always
Ubuntu 24.04 x86_64: EDH's `ubuntu2404` base, on which every PAI image builds. EDH installs and manages the NVIDIA
GRID driver on every desktop; PAI never installs one.

**GPU sizes.** EDH's default VDI profile already allows the `g7`, `g7e`, `g6e` and `g6` families. A team with an EDH
admin can offer a PAI GPU stack bound to the PAI GPU profile `pai-gpu` (`pai edh admin stack create`), which lists
exact sizes: by default the single-GPU sizes of `g6e` and `g7`; multi-GPU sizes only with `--multi-gpu`, because
EDH never stops multi-GPU desktops for idleness. `pai edh doctor` shows the single-GPU `g6e` and `g7` sizes of your
stack's profile (`catalog.gpu-profile`).

A stopped GPU instance gives its capacity back, so at peak demand it may not start again. Each desktop therefore
chooses how firmly it holds its GPU:

| Option | Behaviour | Cost | Start at peak |
|---|---|---|---|
| **Workday hold** (default) | Monday to Friday inside the window (default 08:00-19:00 UTC), EDH starts the desktop and does not stop it for idleness; after the window it stops when idle; weekends off | The GPU price for the hours of the window | Only the morning start can fail |
| On-demand | Starts only when you ask; EDH stops it once idle | Only the hours used | Every start can fail |
| Reserved | Launched into a targeted On-Demand Capacity Reservation that PAI owns and tags `pai:protected=true` and `pai:capacity-use=edh-desktops`, in a private subnet of the reservation's Availability Zone | The reservation is billed around the clock, used or not | Always starts while the reservation lasts and has a free seat |

```bash
pai edh desktop create --name isaac01                                # workday hold (add --install for the PAI software)
pai edh desktop create --name isaac02 --availability on-demand
pai edh desktop create --name isaac03 --availability reserved        # needs edh.reserved
pai edh desktop schedule isaac01 --window 07:00-18:00                # change the window (cluster time)
pai edh desktop schedule isaac02 workday                             # switch an existing desktop
```

The CLI sends the schedule to EDH explicitly after every create, so a changed EDH default never applies to PAI
desktops by accident. Inside the window EDH restarts a desktop that was stopped by hand after about 2 hours, and a
busy or connected desktop keeps running after the window. EDH keeps no record of which desktops use a reservation,
so the CLI remembers its reserved desktops locally, and it warns a week before the reservation ends: after the end,
stopped reserved desktops cannot start until they move off it. Any EDH user can name a reservation by its id, so its
seats are shared: keep the number of reserved desktops at or below the reservation's instance count. Before a
reserved create the CLI shows the reservation's seat use (from AWS, with your AWS credentials).

**Capacity fallback.** If EDH refuses a start because AWS has no capacity for the instance type, `pai edh desktop
start` offers to resize the stopped desktop to the next type in `edh.instanceType` plus `edh.fallbackInstanceTypes`
that the stack's profile allows, and tries once more. It never moves a desktop to another Availability Zone, and it
never resizes a reserved desktop: one this computer recorded, one whose start AWS refused for the reservation's
capacity, or one that EC2 reports as pinned to a reservation. A desktop with the reservation's instance type that
none of these settles is not resized automatically either.

Workday-hold desktops stay up inside the window, so the hours of the window are paid every workday. Close Isaac Sim
before you disconnect: a desktop with GPU use of 10 % or more is never stopped automatically. A stopped desktop still
pays for its disk, so delete desktops you no longer need; your home directory stays.

**Price before you confirm.** `pai edh desktop create` and `start` (and `pai edh run`, `pai edh batch submit`) show the instance's
On-Demand Linux list price per hour, and for workday hold the monthly estimate (the window on about 21 weekdays:
231 h for 08:00-19:00). The price comes from the AWS Price List API with your own AWS credentials; without them,
from EDH's pricing endpoint with your EDH token (a token from before this release lacks that path: run
`pai edh login` once more). When neither answers, the command warns and continues. The price is an estimate before
discounts, storage and data transfer.

## PAI software on desktops

EDH's default Ubuntu 24.04 stack brings the desktop, EDH's NVIDIA GRID driver and DCV. Engineers install the PAI
software themselves, with PAI-owned **SSM Command documents** sent through SSM Run Command with their own AWS
identity ([`desktop/`](desktop/)):

```bash
pai edh desktop create isaac01 --install                 # create, wait for EDH's own setup, then install
pai edh desktop install isaac01                          # install, or update what changed
pai edh desktop install isaac01 --addons ros2,docker     # add-ons, one at a time after the setup
pai edh desktop install isaac01 --status --follow        # what is installed, what runs now
pai edh desktop install isaac01 --logs --step isaacsim
pai edh desktop install isaac01 --cancel
```

- The **setup** document's stages are `base`, `isaacsim` (Isaac Sim 6.2), `isaaclab` (Isaac Lab 3.0), `containers`
  (rootless Podman with the NVIDIA Container Toolkit and CDI) and `pai` (the pai CLI at a pinned commit). Each stage is
  revision-tracked: a re-run skips the stages whose revision is unchanged and whose quick check passes. Add-ons:
  `ros2`, `docker` (rootless, for the desktop owner only) and `isaaclab-image` (the team's Isaac Lab image in the
  owner's Podman storage). The **status**, **cancel** and **logs** documents read or signal; every run logs to
  CloudWatch Logs.
- The documents wait for EDH's bootstrap, check EDH's driver (minimum branch) and the kernel guard, and **never**
  install a GPU driver, change the kernel or reboot a desktop. When EDH's bootstrap did not finish, they stop and say
  so; PAI does not work around EDH's bootstrap.
- They run as root through SSM Agent, so they are a privilege boundary: fixed scripts rendered from this repository,
  parameters validated by SSM, the agent and the script, only pinned artifacts (SHA-256, exact commits, hashed
  locks, signed apt repositories), no secret in a parameter, no listener, nothing written into home folders or
  `/apps`, and the owner taken from EDH's instance tag. A runtime library document holds their shared code; each
  document checks its SHA-256 before using it.
- The CLI refuses the desktops' shared instance role: on a desktop, `--status` without your own identity reads the
  local snapshot. It sends only the documents' `$DEFAULT` versions, at most two PAI commands per desktop, and strips
  control characters from everything it shows.
- **Who may install where.** The PAI desktop user policy (step `OP-A1`) allows `ssm:SendCommand` with exactly the PAI
  user documents, on desktops of this cluster (`edh:ClusterId`, `edh:NodeType=dcv_node`); with IAM Identity Center
  and `desktop_owner_principal_tag`, only on the caller's own desktops (`edh:JobOwner`). It denies every other
  document, Session Manager and EC2 Instance Connect sessions on cluster nodes, EDH tag changes and changes to the PAI
  documents.

The one-time setup renders the documents from a site file outside the repository (`render.py --site`), deploys them
with `enable_desktop_software = true`, and attaches the user policy (`OP-A1`) and the desktop read policy (`OP-I3`).
`pai edh doctor --aws` checks the deployment (`software.*`).

## Training through EDH

### The job catalog

The catalog ([`catalog/`](catalog/)) holds reviewed training and evaluation jobs: `gpu-check`, `isaac-lab-ppo`,
`arena-g1-velocity-eval`, `arena-smoke`, `gr00t-n17-finetune` and more, each with typed settings, presets, a time
limit, its inputs and outputs, and the backends it runs on. Its compiled lock (`catalog/catalog.lock.json`) is what
Terraform and the CLI read; `pai edh catalog compile --check` keeps it current, `pai edh catalog validate` checks
sources and team overlays.

```bash
pai edh catalog                                       # entries x backends x readiness x smoke cost
pai edh run isaac-lab-ppo --preset full --watch       # submit and follow; exit 0, 10 (failed) or 130 (Ctrl-C)
pai edh runs list
pai edh runs logs <run_id> --follow
pai edh pipeline run g1-velocity-train-eval --watch   # train, then evaluate
pai edh run isaac-lab-ppo --local --max-iterations 50 # the same image on this machine's GPU
```

The developer guide [Run PAI training through EDH](docs/training-jobs.md) covers presets, inputs, costs, results,
reruns, local runs, pipelines, the portal and scripting.

### Batch front door

The Batch front door lets engineers submit PAI training to AWS Batch with their EDH sign-in, from a laptop or an EDH
desktop, without AWS credentials. EDH lists only queues and job definitions tagged `edh:visibility:<cluster_id>=true`,
records the signed-in user as each job's owner, and shows users only their own jobs.

| Step | Who | What |
|---|---|---|
| 1 | PAI administrator | The PAI Batch components with `enable_batch = true` (`isaac-lab-on-aws`, `isaac-gr00t-on-aws`): they publish `/<project_name>/scheduling/batch/<component>` |
| 2 | PAI administrator | Build the components' images, then `pai edh admin catalog images <entry ids> --project-name <project_name> --build --write-lock`, then `enable_batch_front_door = true` in `edh-on-aws/infra`: one PAI-owned queue per published component (names start with `pai-`, at the priority of the component's own queue, cancelling jobs that cannot be placed after 600 s), the job definitions of the deployable catalog entries (`<prefix><entry id>`, each with its own job role), the run-records bucket, and the stable, unattached submit policy. `batch_front_door_queues` adds or overrides components by hand; `terraform output catalog_front_door` names why an entry is not deployed |
| 3 | One-time setup (EDH administrator) | Attach the submit policy to EDH's controller role, once (step `OP-I2`); it does not change when components or entries are added |
| 4 | One-time setup (EDH administrator), only on a cluster that also serves non-PAI users | Limit EDH's Batch pages and API to named users with the `AllowedUsers` overlay (step `OP-C5`) |
| 5 | Engineers | `pai edh run <entry>`; for raw definitions `pai edh batch definitions`, `pai edh batch submit --definition <name>`, `pai edh batch logs <job-id> --follow` |

The CLI submits every job by the revision ARN of an ACTIVE job definition, always sends an execution timeout, never
sends an owner field, and refuses environment values that look like secrets (they are visible in the job
description). Remove a component from the front door (apply `edh-on-aws/infra` without it) before destroying the
component.

### EKS front door

[`eks/`](eks/) (one state per cluster; module [`modules/eks-front-door`](modules/eks-front-door/)) lets EDH's "Amazon
EKS Containers" run PAI GPU jobs on a PAI EKS cluster that runs Kubernetes 1.36 or later and has a private API
endpoint. Everything it creates is PAI-owned: an access entry for EDH's controller role (group `pai-edh-submitters`,
no access policy); the namespace `edh-jobs` with a Role for exactly the calls EDH makes (Jobs: create, get, list,
delete; Pods: list); quota, limits and a priority class that never preempts; a NetworkPolicy that allows DNS, the Pod
Identity agent and TCP 443 to public addresses only; one Pod Identity role that reads the configured S3 prefixes and
writes only under `<outputs bucket>/edh-runs/<profile>/`; and native admission policies that complete EDH's Job
from a job profile (GPU limit, EDH pool, tolerations, a service account without an API token, `/dev/shm`, deadline,
retry rules, TTL, priority, output variables) and refuse every other Job.

Order of applies: (1) `edh-on-aws/infra`; (2) the cluster's own root (for Cosmos: `eks_endpoint_public_access_cidrs`,
`eks_kubernetes_version` 1.36 or later, `eks_edh_node_groups`, EDH's controller security group id in
`eks_cluster_api_ingress_security_group_ids`, the role that runs Terraform in `eks_admin_principal_arns`) with
`edh_cluster_ids = []`; (3)
`terraform -chdir=edh-on-aws/eks apply -var-file=<cluster>.tfvars`; (4) the cluster root again with
`edh_cluster_ids = ["<cluster_id>"]`, which is refused until step 3 has written `/<project_name>/edh/eks/<cluster>`
with `ready = true`. Then `pai edh init --refresh`. Teardown runs in reverse, tag off first. Kill switch:
`quota = { gpus = 0 }`. Engineers use `pai edh run <entry> --backend eks` or `pai edh eks clusters|submit|list|show|
logs|cancel|images`. Run live on 2026-12-21 against a Kubernetes 1.37 cluster (the Cosmos root); see
[Validation status](#validation-status).

## Software package management

| What | Command | Who | Details |
|---|---|---|---|
| PAI desktop software (Isaac Sim, Isaac Lab, containers, the pai CLI, add-ons) on any desktop | `pai edh desktop install <desktop>`, `pai edh desktop create <name> --install` | Engineers, own AWS identity | [`desktop/`](desktop/); documents deployed by `edh-on-aws/infra` (`enable_desktop_software`) |
| Desktop image (optional; Ubuntu 24.04, EDH's GRID driver, the setup stages baked in) | `pai edh image bake` (dry run), `--execute` to bake; `pai edh image list`, `show`, `list --builders` | PAI maintainer, own EDH token and AWS credentials | [`images/pai-isaacsim6/`](images/pai-isaacsim6/). A temporary EDH desktop on EDH's Ubuntu 24.04 x86_64 stack in project pai-image-bake; EDH's bootstrap installs the NVIDIA driver (PAI never does); PAI's SSM documents image-prepare, setup and image-generalize; a private AMI tagged `pai:stack` and `pai:protected=true`; EDH deletes the builder |
| GPU software stack and the PAI GPU profile in one step (optional; Ubuntu 24.04 x86_64) | `pai edh admin stack create --from-base ubuntu2404` (early tests) or `--from-image latest`; `--dry-run` prints the EDH API payloads | EDH admin, own admin token | Profile `pai-gpu`: the single-GPU sizes of g6e and g7 (`--families`, `--multi-gpu`, `--instance-types`), checked against the cluster's allow and deny lists, the Region's offerings and x86_64; idempotent |
| Version catalog: N on the stack, N-1 for rollback | `pai edh admin stack register`, `rollover --ami <id>`, `rollover --rollback`, `retire`, `status` | EDH admin, own admin token | Existing desktops keep their image; new desktops get N |
| Catalog images (the run-contract layer, locked by digest) | `pai edh admin catalog images [ID]... [--build] [--builder registry\|podman\|docker] [--write-lock [FILE]] [--dry-run]` | PAI administrator, AWS credentials | Resolves the catalog's images in ECR, appends the run-contract layer under `<base tag>-pairun1-<build>-<base digest>` (never moves a tag, pulls nothing by default) and writes `edh-on-aws/infra/catalog-images.auto.tfvars.json` |
| PAI containers from Amazon ECR on desktops (rootless Podman, GPUs through CDI, pinned by digest) | `pai edh container login`, `pull <image>[:tag]`, `run`, `list`, `check`; `policy` prints the read-only ECR policy | Engineers; `enable_desktop_containers` in `edh-on-aws/infra` creates the policy, and the one-time setup attaches it to EDH's desktop role (`OP-I3`) | [`containers/`](containers/) |
| The `pai` CLI and PAI Python environments in `/apps` | `pai edh env sync` (maintainers), `module load pai` (everyone) | PAI maintainers; an EDH administrator creates `/apps/pai` once | [`env/`](env/) |

## One-time setup

PAI never changes what EDH owns. Instead, whoever installs EDH and PAI in the account applies PAI's side of EDH once,
with their own admin rights; after that, users do everything themselves. There is no ongoing operator role.

1. The PAI administrator applies `edh-on-aws/infra`. It discovers the cluster read-only, creates PAI-owned resources,
   and renders the one-time setup (`pai edh admin bundle render`): `<prefix>-<cluster_id>.bundle.md` (the runbook),
   `.bundle.json` (the steps) and `.operator.tfvars.json` (the inputs of [`operator/`](operator/)), with a revision
   number and a digest.
2. The steps are applied in order. Each names its owner: **EDH administrator** (network, IAM attachments, EDH
   configuration), **PAI administrator** (PAI's own Terraform and read-only checks), **PAI maintainers** (images) or
   **Account administrator** (account-wide settings). Each is **required** or **optional**:
   - required: the network steps (`OP-N*`, with `OP-N10` only where VPC Block Public Access blocks ingress), the
     guardrail (`OP-I1`), the IAM simulation of EDH's controller role (`OP-I1.1`, read only, when reservations back
     reserved desktops), the Batch submit policy (`OP-I2`, with the front door), the PAI desktop policies on EDH's
     desktop role (`OP-I3`: the read-only ECR policy with `enable_desktop_containers`, the desktop software read
     policy with `enable_desktop_software`), the PAI directory groups and users (`OP-C6`), the PAI desktop project
     with its budget and EDH's default Ubuntu 24.04 stack (`OP-C4.1`), the screenshot decision (`OP-C9`), the
     cost-allocation tags (`OP-A2`), and the owner-scope attribute (`OP-A4`, only with `desktop_owner_principal_tag`);
   - recommended: per-user AWS identities with the PAI desktop user policy (`OP-A1`), keeping PAI identities away
     from EDH-owned resources and the PAI documents (`OP-A3`), no public SSM document sharing (`OP-A5`), the
     run-records read policy on EDH's desktop role (`OP-I4`), a trusted portal certificate (`OP-C1`), and the Batch
     allow-list (`OP-C5`, only on a cluster that also serves non-PAI users);
   - optional: the PAI desktop image, its VDI profiles and stacks (`OP-C7`, `OP-C2`, `OP-C3.2`, `OP-C3.3`,
     `OP-C3.4`, `OP-C4.2`, `OP-C4.3`), and the hardening step `OP-C8`.
3. `pai edh admin bundle verify --aws` checks every AWS step by its effect (read only; exit 9 while a required step is
   missing; optional steps never fail it), then `pai edh doctor --aws` checks the integration end to end. The PAI
   network is released to PAI's components only after the guardrail is attached to EDH's controller role.
4. Each team runs `pai edh init --cluster-id <cluster_id> --project <desktop_project>` once, and
   `pai edh init --refresh` after each change of the PAI deployment, and commits the `edh` block to its own fork.

Reservations for reserved desktops are created and owned by the PAI administrator (`capacity_reservations`, or
`existing_capacity_reservation_ids`): Terraform adds both tags, and the plan refuses reservations that EDH created.
Every step has an id, exact commands, a check and a rollback. The bundle also carries the teardown (`OP-T*`) and EDH
upgrade (`OP-U*`) steps, so removal never depends on PAI's state. The
[one-time setup guide](docs/one-time-setup.md) lists them in order.

## Checking everything: `pai edh doctor`

`pai edh doctor` is read-only: every EDH call is a GET, every AWS call a Describe, Get, List or Simulate call, and it
never renews the token. It exits 0 when nothing fails and 9 when a check fails; `--json` prints one `pai.edh/v1`
document with every check, its status and its remediation.

| Area | Checks (keys) | Needs |
|---|---|---|
| Configuration | `cfg.endpoint`, `cfg.cluster`, `cfg.user`, `cfg.tls`, `cfg.team` (the settings `pai edh init` wrote), `cfg.availability` | — |
| Network and TLS | `net.reach`, `tls.verify` (pin or chain, expiry) | — |
| Token | `token.local` (store, file mode), `token.server` (valid, expiry, renewal), `token.scope` (every command covered, current scope document; the front doors count only where the team uses them), `token.breadth` (no wildcard or admin paths) | your token |
| EDH | `edh.version`, `catalog.gpu-stack`, `catalog.stack`, `catalog.profile`, `catalog.gpu-profile`, `catalog.project`, `budget.desktop`, `desktops.active`, `batch.queues`, `batch.definitions` | your token |
| Job catalog | `catalog.lock` (the lock parses, its digests hold, it needs no newer CLI), `catalog.compile` (the committed lock matches its sources), `catalog.readiness` (the readiness of `pai edh catalog`; fails only for entries in `edh.catalog.required`), `catalog.drift`, `catalog.contract` | the lock; your token for readiness |
| EKS front doors | `eks.namespace`, `eks.user-label`, `eks.access`, `eks.clusters`, `eks.version`, `eks.reach` | your token and `edh.eks` |
| AWS (`--aws`) | `aws.identity`, `edh.ready`, `edh.version` (SSM), `edh.account-region`, `edh.high-scale`, `edh.endpoint`, `edh.team`, `iam.guardrail`, `iam.desktop-reservations`, `iam.guardrail-lambdas`, `capacity.targeted`, `capacity.reserved`, `network.bpa`; the PAI desktop software: `software.settings` (also a missing release floor, other documents not denied), `software.documents`, `software.runtime` (the runtime library's revision), `software.sharing`, `software.revision`, `software.logs`, `software.skew`; per EKS front door: `eks.cluster:<name>` (Kubernetes 1.36 or later, no API endpoint open to every address), `eks.access-entry:<name>` (EDH's role with exactly the submitter group and no access policy) | your AWS credentials |

`pai doctor` also runs the token-based EDH checks when EDH is configured. There they are warnings and do not change
its result; `pai edh doctor` fails on them.

## Troubleshooting

Run `pai edh doctor` first (and `pai edh doctor --aws` with AWS credentials); every failing check names its fix.

| Symptom | Cause | Fix |
|---|---|---|
| `TLS verification failed`, or `does not match edh.tlsPinSha256` | The portal uses EDH's self-signed certificate, or it was replaced | Read the current pin (`pai edh admin tls-pin --from-acm <arn>`, or `pai edh init --tls-pin-from-acm <arn>` for the team) and sign in again with `pai edh login --tls-pin <sha256>`, or set `edh.caBundle` for a private CA |
| Connection timeouts to the portal or the DCV gateway | Your network's egress address is not on EDH's client allow-list | Ask an EDH administrator to add your network (step `OP-N8` for machine clients); use your VPN |
| Timeouts although your network is allowed, and `network.bpa` fails | VPC Block Public Access is on for the account and Region | An EDH administrator adds an `allow-bidirectional` exclusion for exactly the subnets the doctor lists (step `OP-N10`). Never exclude the whole VPC or the PAI subnets |
| `catalog.stack` fails: EDH's stack lookup calls `GET /api/ldap/user` | EDH 26.11.0 reads your directory entry with your own token while it lists stacks | `pai edh login` with a CLI whose scope document includes it |
| `catalog.stack` fails: neither a PAI GPU stack nor EDH's default Ubuntu 24.04 stack is visible | EDH's default stack is not attached to your desktop project | Ask an EDH administrator to attach it (step `OP-C4.1`), or set `edh.softwareStackId` |
| `pai edh desktop install`: not deployed (exit 4) | The PAI desktop software is not deployed in this account and Region | The PAI administrator renders the documents and applies `edh-on-aws/infra` with `enable_desktop_software = true` |
| `pai edh desktop install`: the shared role is refused, or AccessDenied (exit 3) | No own AWS identity, or no PAI desktop user policy on it | Sign in with your IAM Identity Center profile that carries the policy (`OP-A1`); in the owner scope, the attribute of `OP-A4` |
| `pai edh desktop install` waits for EDH's bootstrap, or stops on the driver (exit 6 or 5) | EDH's own setup has not finished, or EDH's driver is missing or below the minimum | Wait, or re-create the desktop; EDH's administrator raises the cluster's GRID driver setting. PAI never installs a driver |
| `software.runtime` fails | The runtime library is missing or does not match its revision | Render the documents again and apply `edh-on-aws/infra`; never edit a document by hand |
| A catalog entry is `not-deployed` | Its image is not locked, its component is not deployed, or an adoption value is missing | `pai edh catalog` and `terraform output catalog_front_door` say which; the PAI administrator fixes it |
| `not logged in` or HTTP 401 | No token, or it expired or was revoked | `pai edh login`; on a new machine with Secrets Manager storage, refresh your AWS sign-in first |
| `Feature not available` on Batch or EKS commands | You are not on EDH's allow-list, or the feature is off | Ask an EDH administrator (step `OP-C5`); `pai edh doctor` (`eks.access`) |
| `eks.cluster:<name>` fails | The cluster runs Kubernetes below 1.36, or its public endpoint is open to every address | The cluster's own root: `eks_kubernetes_version`, `eks_endpoint_public_access_cidrs` |
| A start is refused for insufficient capacity | No capacity for the type in the desktop's Availability Zone | Accept the offered fallback type, try later, or use the reserved option |
| `the reservation has ended` | The capacity reservation's end date passed | Ask the PAI administrator for a new reservation, or recreate the desktop with workday hold |
| EDH refuses new desktops | The project's AWS budget is used up (`budget.desktop`) | Delete unused desktops; ask your team lead to raise the budget |
| No price estimate | Neither the AWS Price List API nor EDH's pricing endpoint answered | `pai edh login` once more for the current scope; the command continues without a price |
| `pai edh share grant`, `revoke` or `link` asks for your EDH password | EDH 26.11.0 accepts sharing changes only from a portal sign-in | Type the password: the CLI signs in once for this one change and keeps nothing; or add `--portal` |
| `iam.guardrail` fails | The guardrail policy is not attached to EDH's controller role | An EDH administrator attaches it (step `OP-I1`) |
| `you already have 4 Linux desktops` | EDH's per-user limit | Delete a desktop you no longer need |

## Not in this component (yet)

- EKS steps in pipelines (Batch and local steps work), and the job logs of EKS runs in CloudWatch (the front door
  ships no logs yet: `kubectl logs` with a viewer access entry, or the run records).
- A `tools` add-on and mirrors for PyPI, GitHub and the apt repositories of the desktop software.
- Shared, reservation-backed desktop pools.
- EDH clusters shared with untrusted teams.

## Validation status

| Item | Status |
|---|---|
| Deployment of the Terraform roots into a test account with an EDH 26.11.0 cluster (PAI subnets inside EDH's VPC) | Applied 2026-12-18 to 2026-12-21: `edh-on-aws/infra` (several passes), `edh-on-aws/operator` (the AWS steps of the one-time setup: the PAI address range on EDH's VPC, the guardrail on eight EDH roles, among them the controller role and EDH's Spot interruption capture role, the Batch submit policy, and the desktop-role policies with the run-records read grant), `foundation/infra` with `network_mode = "existing"`, and `isaac-lab-on-aws/infra` and `isaac-gr00t-on-aws/infra` with `enable_batch = true`. The Isaac Lab and GR00T N1.7 training images were built with AWS CodeBuild and locked with `pai edh admin catalog images <entry_ids> --build --write-lock`, and `edh-on-aws/infra` deployed the catalog job definitions, with the Hugging Face token mapped through `catalog_secrets`. The real applies found five defects that the offline tests missed, all fixed: SSM step names with hyphens, one policy on several roles in the operator root, the Foundation's missing existing-network mode, the `pai` stage's Git LFS checkout, and the verify step's check helper. Not applied yet: `edh-on-aws/eks`, `cosmos-on-aws/infra` |
| PAI desktop software on a live desktop (install, idempotent re-run, cancel, add-ons, authorization both ways, use on the desktop) | Run 2026-12-21 on a `g7.8xlarge` desktop on EDH's Ubuntu 24.04 stack with EDH's GRID driver 595.91.07: `pai edh desktop install` installs every stage (Isaac Sim takes about 6 minutes) and the verify step passes; a re-run skips the finished stages and takes under 2 minutes. On the desktop, `pai edh login` works with the EDH settings from `/etc/pai/config.json`, and Isaac Lab training runs in the desktop's Isaac Lab 3.0 (`Isaac-Lift-Franka`, 64 environments) work: 5 iterations without a viewer, and 300 iterations in the Newton OpenGL viewer (`--visualizer newton_gl`). Failed: the Kit viewer (`--visualizer kit`) crashed after about 26 seconds with CUDA error 719 on the desktop's NVIDIA RTX PRO 4500 GPU. Not run yet: cancel, add-ons, the smoke test, authorization both ways, playing a cloud-trained checkpoint back on the desktop |
| Offline pre-checks: unit tests for the `pai edh` commands, the desktop documents, the catalog, the run contract and the front doors (`pytest tests`), with sanitized EDH 26.11.0 shapes, botocore-model-checked AWS fakes and a loopback TLS stand-in | Run 2026-12-21: 2306 tests pass; 35 are skipped on macOS (1 desktop-document test that needs Linux, 34 admission-policy checks against a local Kubernetes 1.36 API server, which run only with `PAI_EDH_KUBE_ASSETS`). They are pre-checks, not a substitute for a deployment |
| Offline pre-checks: `terraform fmt`/`validate`, `terraform test` with mocked providers, the ownership-boundary test, the hygiene test, `shellcheck` on the rendered documents | Run 2026-12-21: `fmt` and `validate` pass for every changed root; `terraform test` passes for `infra/` (72 runs; render the example documents first with `python3 -I edh-on-aws/desktop/render.py --example`), `operator/` (10), `eks/` (11), `modules/eks-front-door/` (26) and its `job-shape/` (4), `modules/catalog-iam/` (5), `isaac-lab-on-aws/infra` and `isaac-gr00t-on-aws/infra` (3 each) and `cosmos-on-aws/infra` (20); `foundation/infra` validates |
| Read-only `pai edh` commands against a live EDH 26.11.0 cluster (`catalog`, `run gpu-check --dry-run`, `run gr00t-n17-finetune --dry-run`, `desktop install --dry-run`, `eks clusters`, `whoami`, `desktop list`, `batch queues`, `doctor --aws`) | Run 2026-12-17 to 2026-12-21 over a pinned TLS connection; 29 checks of `doctor --aws` pass. `eks clusters` lists the PAI EKS cluster as ready with its job profiles (run 2026-12-21) |
| Training through the Batch and EKS front doors (test jobs complete, owner tag, outsiders refused, run records) | Batch front door run 2026-12-21. These jobs went through EDH to a PAI queue, pulled their image in 7.5 to 8.5 minutes and succeeded: `pai edh run gpu-check --watch` (about 1 minute of capacity wait for a `g6e.4xlarge` in the PAI subnets; NVIDIA L40S, CUDA 12.8), `gpu-check-gr00t` on the GR00T compute, `isaac-lab-ppo` with the smoke preset (10 PPO iterations of the G1 velocity task, checkpoints uploaded) and with `--task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000` (9 min 26 s of running after the image pull, about $0.85, `model_999.pt`), and a 15-step smoke fine-tune of `gr00t-n17-finetune --embodiment ur3` on the UR3 demonstrations (about 17 minutes end to end, 35.5 GiB of outputs). The run records name the EDH user as owner, the jobs appear on the EDH portal's AWS Batch page for that user, `--watch` exits 0 when the run succeeds and non-zero when it fails, and `pai edh runs list` (also with `--entry` and `--since`), `show`, `watch`, `logs` (also with `--tail`), `artifacts` (also with `--include` and `--download`) and `cancel` work with explicit run ids; the cancelled job uploaded its outputs so far. Getting there fixed the submit policy (AWS Batch also checks `batch:TagResource` against the job queue and the job definition, and the definition by name) and `runs logs` for a job that has not started yet; the first GR00T run got 401 from Hugging Face until the token was mapped with `catalog_secrets` and its account accepted the licence of `nvidia/Cosmos-Reason2-2B`. Failed: `isaac-lab-ppo` with `Isaac-Lift-Cube-Franka-v0`, because the catalog image's Isaac Lab 3.0.0-beta2 looks for the Franka model at a path that NVIDIA's asset server no longer serves. EKS front door run 2026-12-21 on a Kubernetes 1.37 cluster: `pai edh run gpu-check --backend eks --watch` went through EDH to the `edh-jobs` namespace, the admission policies completed EDH's Job (GPU limit, pool, tolerations, a service account without an API token, deadline, retries), the Cluster Autoscaler scaled the EDH GPU pool from zero (13 minutes, mostly waiting for g6e.4xlarge capacity), and the job succeeded (NVIDIA L40S, CUDA 12.8) with the EDH user as owner. Getting there fixed four defects of the front door: CEL literals of mixed types and JSONPatch outside the mutation (the API server refused both policies), `podReplacementPolicy` with the pod failure policy, the job-seconds cap below the catalog's 24-hour entry, and a LimitRange that showed a change on every plan. EDH's portal lists these jobs at `/containers/eks/list?namespace=edh-jobs` (its list page shows one namespace, `default` unless given). Not run yet: outsiders refused, pipelines, local runs, the Arena entries, the full GR00T fine-tune, the four-GPU entry, the offline model archives, `pai edh runs keep`, `@last` in place of a run id, a launch from the portal |
| GPU desktops through `pai edh desktop create` (private session, the three availability options, schedules, capacity fallback, containers with GPUs through CDI), desktop sharing (`pai edh share`), image bakes | Not run yet (the test desktop was created in the EDH portal) |
