# How EDH and PAI work together (reference)

Status (2026-12-21): [partly tested live](../../README.md#validation-status).

What you get: who owns what, how a desktop and a job work, what each folder does, and the words these docs use.
It takes about 10 minutes to read (an estimate).

## Overview: what EDH owns and what PAI owns

EDH (Engineering Development Hub) is the open-source portal in your AWS account that gives you GPU desktops and runs
your jobs. PAI (Physical AI Toolchain) is this repository: the training, simulation and data components that EDH
connects to. Both run in the same AWS account and Region.

PAI uses EDH only for GPU desktops and to submit jobs to AWS Batch or Amazon EKS (EDH's container front doors). It
uses no EDH HPC queues and no EDH Workflows.

<p align="center">
  <img src="../images/architecture-overview.png" alt="Overview diagram of one AWS account and Region. Your AWS identity column holds Systems Manager Run Command. An EDH-owned box holds the portal load balancer, the controller, the DCV connection proxy and the GPU desktops. A PAI-owned box holds AWS Batch, Amazon EKS, the job catalog, Amazon S3, Amazon ECR, CloudWatch and AWS Budgets." width="1200"/>
</p>

Figure 1 (Draft). What EDH owns and what PAI owns. You use your EDH sign-in for desktops and jobs, and your own AWS
identity to install the PAI software. EDH's controller role makes the three calls into PAI. The one-time setup runs
along the bottom.

Correction until the figures are exported again: Figure 1 labels the Amazon EKS box "Cosmos cluster" and lists
Cosmos among the jobs that write outputs. In Figure 3, step 16 calls it the cluster "for NVIDIA Cosmos". Read it as
any PAI EKS cluster: the live test ran `gpu-check` on one built from `cosmos-on-aws/infra`.
[Run jobs on your Amazon EKS cluster](../run-on-eks.md) has the Cosmos status.

- EDH owns the portal and its controller, the DCV connection proxy, and the GPU desktops with their NVIDIA GRID
  driver. The proxy carries your remote desktop session (Amazon DCV).
- PAI owns the AWS Batch compute, the optional EKS cluster and the job catalog. It also owns the images in Amazon
  ECR, the data in Amazon S3, the install and AWS Batch job logs, and the desktop budget.
- EDH's controller role, the AWS role EDH uses to start desktops and submit jobs, makes three calls into PAI. It
  checks the desktop budget and submits AWS Batch jobs under PAI's submit policy. It also sends EKS jobs through
  PAI's access entry, the EKS permission that lets EDH in.

The one-time setup connects PAI to your EDH cluster once, with admin rights. It adds a PAI address range to EDH's
network and attaches PAI's policies to EDH's roles ([every step](setup-steps.md)).

## GPU desktops: EDH runs them, PAI adds the software

<p align="center">
  <img src="../images/architecture-gpu-desktops.png" alt="Diagram of a GPU desktop. EDH's portal and controller launch it, and the DCV client connects through EDH's DCV connection proxy. The pai CLI calls Systems Manager Run Command, whose agent runs PAI's install stages next to EDH's GRID driver. A PAI-owned box holds an optional image, Amazon S3, CloudWatch and ECR." width="1200"/>
</p>

Figure 2 (Draft). GPU desktops: EDH runs them, PAI adds the software. EDH starts the desktop on its Ubuntu 24.04
stack with its NVIDIA GRID driver. `pai edh desktop install` sends PAI's install scripts through Systems Manager Run
Command with your own AWS identity, never through EC2 user data.

EDH starts each desktop from a software stack (the OS image) and manages its GPU driver. From your own computer,
`pai edh desktop install <desktop>` installs five stages: base packages, Isaac Sim, Isaac Lab, containers and the
pai CLI. A re-run skips the stages that are up to date. The scripts run as root, so they never install a GPU driver,
change the kernel or reboot ([every rule](security.md#what-the-desktop-software-may-do)). The pai CLI on the desktop
is a second option; these docs run pai on your own computer.

Tested live: the install on a G7 desktop created in the EDH portal. Not tested live: `pai edh desktop create` and
`pai edh desktop connect`, which the figure also shows.

## Training jobs: EDH submits them, PAI runs them

<p align="center">
  <img src="../images/architecture-training-jobs.png" alt="Diagram of training jobs. EDH's controller role submits jobs to PAI's AWS Batch queues and to the edh-jobs namespace on Amazon EKS, which admission policies guard. Jobs run on PAI's GPU compute and write to Amazon S3. The PAI-owned box also holds the job catalog, Parameter Store, ECR and CloudWatch." width="1200"/>
</p>

Figure 3 (Draft). Training jobs: EDH submits them, PAI runs them. You launch catalog jobs with your EDH sign-in, and
EDH records you as the owner. EDH's controller role submits them to PAI's AWS Batch queues under PAI's submit policy.
On a PAI EKS cluster, it uses the namespace `edh-jobs` and PAI's access entry.

Each AWS Batch job runs with its catalog entry's own job role. Every EKS job shares one role for the namespace.

Tested live: AWS Batch with several entries, and EKS with `gpu-check` on Kubernetes 1.37. Not tested live: a launch
from the EDH portal. The [live-test record](validation.md) lists every run.

## What happens when you run a job

Tested live on AWS Batch. The diagram follows the smoke run of `isaac-lab-ppo`, the entry's default preset.

```mermaid
sequenceDiagram
    autonumber
    actor You
    participant CLI as pai CLI on your computer
    participant EDH as EDH portal and<br/>controller role
    participant Batch as AWS Batch<br/>PAI queue and GPU compute
    participant S3 as Amazon S3<br/>run records and outputs
    participant CW as Amazon CloudWatch Logs
    You->>CLI: pai edh run isaac-lab-ppo --watch
    CLI->>EDH: read the queues and job definitions<br/>you may use, with your EDH token
    CLI-->>You: the plan: settings, time limit and cost
    You->>CLI: confirm, or pass --yes
    CLI->>EDH: submit the active job definition revision,<br/>with a timeout and no owner field
    EDH->>Batch: the controller role submits under<br/>PAI's submit policy, owner from your token
    Batch->>Batch: run with the entry's job role<br/>and its image locked by digest
    Batch->>S3: run record, heartbeat every minute,<br/>log parts every 5 minutes
    Batch->>CW: the job's log lines
    Batch->>S3: outputs, metrics and the final status
    CLI->>EDH: follow your job list, at most once a minute
    CLI-->>You: exit 0 on success, 10 on failure
```

The run recorder (`pai-run`) is a small layer in each catalog image whose entry uses it. It saves the run record
and logs to Amazon S3 and keeps the outputs of a failed run. It never stops a run because of its own failure
([how it works](../../catalog/job-layer/README.md)).

`pai edh runs list` and `pai edh runs show <run id>` need only your EDH sign-in. The run's result line,
`pai edh runs logs` and `pai edh runs artifacts` also need your own AWS credentials
([what works with which identity](../training-jobs.md#what-works-with-which-identity)). On a desktop, an optional
read-only policy on EDH's desktop role can stand in for them (runbook step OP-I4, not tested live).

## What each folder of edh-on-aws does

| Folder or part | What it does | Who runs it |
|---|---|---|
| [`infra/`](../../infra/) | Reads EDH's settings, creates PAI's resources, writes the runbook into `infra/build/` | You, with AWS admin rights |
| [`operator/`](../../operator/) | Adds the PAI address range and attaches PAI's policies to EDH's roles | You, once, with admin rights on EDH's side |
| [`desktop/`](../../desktop/) | The install scripts and their renderer | You render; `pai edh desktop install` sends |
| [`catalog/`](../../catalog/) | The job catalog: entries, pipelines, schemas and the compiled lock | You; your team adds entries |
| [`catalog/job-layer/`](../../catalog/job-layer/) | The run recorder, added to each catalog image whose entry uses it | You, when you lock the images |
| [`eks/`](../../eks/), [`modules/eks-front-door/`](../../modules/eks-front-door/) | Connect one PAI EKS cluster to EDH | You, once per cluster (optional) |
| [`modules/catalog-iam/`](../../modules/catalog-iam/) | Each entry's job-role policy, built from the lock | `infra/` |
| [`pai edh` commands](../../../pai/edh/) | Sign-in, desktops, the catalog and runs, admin commands, the doctor | You, on your own computer |
| [The guardrail](../../infra/guardrail.tf) | The deny-only policy for EDH's roles | `infra/` creates it; the runbook attaches it |
| [`images/`](../../images/) | An optional desktop image with the software preinstalled | You (optional, not tested live) |
| [`containers/`](../../containers/) | How to run PAI's training images on a desktop, and their read-only ECR pull policy | `infra/` creates the policy; the runbook attaches it |
| [`env/`](../../env/) | An optional shared pai CLI in `/apps` | You (optional, not tested live) |
| [`tests/newcomer/`](../../tests/newcomer/) | The newcomer journey on a fresh Ubuntu 24.04 computer | You, to check a deployment |

With a team, the runbook names an owner for each step:
[who usually does which step](setup-steps.md#with-a-team-who-usually-does-which-step).

## Design rules

- PAI never writes what EDH owns. Its Terraform reads EDH's settings and creates PAI's resources only. Every
  EDH-side change is a runbook step that you apply yourself, mostly with `edh-on-aws/operator`.
  [`tests/test_edh_ownership_boundary.py`](../../../tests/test_edh_ownership_boundary.py) checks that no other
  Terraform folder makes such a change.
- Each step is verified by its effect, not by a checkbox. `pai edh doctor --aws` (tested live) and
  `pai edh admin bundle verify --aws` (not tested live) read the result.
- The EDH admin sign-in stays on your computer. It lasts 8 hours, cannot be renewed and never goes to Secrets
  Manager. Keep it out of CI, and run `pai edh logout --role operator` when you are done.
- Private by default. PAI's subnets get no public IP address and no internet gateway route, and TLS verification is
  always on. An EKS cluster needs its private API endpoint on.
- You act with your own identity. Installs use your own AWS identity, never the desktops' shared role. Jobs run
  under your EDH sign-in.
- Software is versioned. Install stages carry revisions, and jobs run images locked by digest: one exact image
  version each.

## Words used in these docs

### The setup

| Term | What it means here |
|---|---|
| EDH (Engineering Development Hub) | The open-source portal in your AWS account for GPU desktops and jobs |
| PAI (Physical AI Toolchain) | This repository: the training, simulation and data components that EDH connects to |
| One-time setup | Connecting PAI to your EDH cluster once, with admin rights |
| Bundle, bundle step, OP-* id | The setup runbook in `edh-on-aws/infra/build/` (never commit it), one of its steps, and that step's lookup id |
| Operator folder, operator token | `edh-on-aws/operator`, the EDH-side Terraform folder; the 8-hour EDH admin sign-in (`--role operator`) |
| Ongoing operator role | Not used: there is no such role, and nobody runs the integration after the setup |
| PAI administrator, EDH administrator, account administrator, PAI maintainer | You, when you work alone ([roles for a team](setup-steps.md#with-a-team-who-usually-does-which-step)) |
| PAI-owned, EDH-owned | Created by PAI's Terraform; created by EDH's installer |
| Foundation | PAI's base layer (`foundation/infra`): buckets, image repositories, roles and, with EDH, a borrowed network |
| Components | Isaac Lab and GR00T, with their AWS Batch compute |
| Doctor | `pai edh doctor`: a read-only check that prints a fix for each failure |
| Project (two meanings) | The EDH desktop project (default `pai`) or the PAI `project_name` (default `physical-ai`); say which |

### Network, trust and roles

| Term | What it means here |
|---|---|
| Guardrail | A deny-only policy that keeps EDH's account-wide roles off PAI's tagged resources |
| Secondary CIDR, PAI address range | An extra address range for PAI inside EDH's network |
| Topology `edh_vpc`, `peered` | PAI inside EDH's network (default, tested live), or peered to it (not tested live) |
| Client allow-list, prefix list | The address ranges that may reach EDH's portal and desktops |
| VPC Block Public Access | An account setting that blocks internet traffic; only when it is on do EDH's public subnets need exclusions |
| TLS pin, certificate pin | The fingerprint of EDH's self-signed portal certificate, so pai trusts that portal |
| CA bundle | Your company's CA file, for a portal certificate from a private CA |
| Scoped API token | The sign-in token that pai keeps and renews; it calls only what pai needs |
| Controller role | The AWS role EDH uses to start desktops and submit jobs |
| Desktop role, shared instance role | The machine role that every desktop shares, so pai never installs with it |

### Desktops

| Term | What it means here |
|---|---|
| Site file | Your desktop-software settings, kept outside the repository |
| SSM Command documents, desktop software, stages | PAI's install scripts and their steps: base, Isaac Sim, Isaac Lab, containers, pai CLI |
| Privilege boundary | The scripts run as root, so they never install a GPU driver, change the kernel or reboot |
| PAI desktop user policy (OP-A1) | The install permission: one AWS identity may send PAI's install scripts, nothing else |
| Owner scope | Each user installs only on their own desktops (needs IAM Identity Center) |
| Workday hold, on-demand, reserved | Desktop availability: a weekday window (default); only when started; a reservation billed around the clock |
| Capacity fallback | Trying the next instance size when AWS has no capacity for yours |
| Software stack, PAI GPU stack, VDI profile | The OS image a desktop starts from; EDH's default Ubuntu 24.04 stack is enough |
| Shared environments, `/apps`, `module load pai` | An optional shared pai CLI for all desktops; the install already puts pai on yours |
| Bake, rollover, N-1 | Building a desktop image with the software inside; keeping the previous image for rollback |
| Smoke test (desktop install) | A short self-test after the install (`--smoke --accept-eula`) |

### Jobs

| Term | What it means here |
|---|---|
| Front door: Batch front door, EKS front door | The CLI's words for training through EDH on AWS Batch or on your EKS cluster |
| Job catalog, entry, preset | The ready-made jobs; one job; its size (smoke: a short test, full: a real run) |
| Run contract, `pai-run`, job layer | The run recorder in each catalog image whose entry uses it: record, logs and outputs, even when a job fails |
| Image lock, locked by digest | The exact image versions jobs run (`catalog-images.auto.tfvars.json`, never committed) |
| Run record, run id | What pai saves about a run; the run's name, printed at the start |
| Readiness states, drift | Whether an entry can run here, and why not; drift: deployed from another catalog version |
| Overlay, the team's lock | Your team's own catalog entries and their compiled list, in your fork |
| Adoption values | Values only you can supply, such as a dataset or a model archive |
| Batch allow-list, `AllowedUsers` overlay (OP-C5) | The Batch user list: which EDH users may use EDH's Batch pages and API; only on clusters shared with non-PAI users |
| Access entry, Pod Identity, admission policies | How EKS lets EDH in, gives jobs their AWS role, and checks each job |
| Kill switch | `quota = { gpus = 0 }`: no new EDH job gets a GPU on EKS; running jobs keep running until their deadline |

## Next

- [The setup runbook, step by step](setup-steps.md)
- [Security and identities](security.md)
- [Live-test record](validation.md)
