# How EDH and the PAI Toolchain work together

EDH (Engineering Development Hub) is the open-source portal in your AWS account that gives engineers GPU desktops and
runs their jobs. The Physical AI Toolchain (PAI Toolchain) is this repository: the training, simulation and data
components that EDH connects to. Both run in the same AWS account and Region.

The PAI Toolchain uses EDH for two things only: GPU desktops, and submitting jobs to AWS Batch or Amazon EKS. It uses
no EDH HPC queues and no EDH Workflows.

## What EDH owns and what the PAI Toolchain owns

<p align="center">
  <img src="../images/architecture-overview.png" alt="One AWS account and Region. EDH owns the portal load balancer, the controller, the DCV connection proxy and the GPU desktops. The PAI Toolchain owns AWS Batch, Amazon EKS, the job catalog, Amazon S3, Amazon ECR, CloudWatch and AWS Budgets. Engineers reach desktops and jobs with their EDH sign-in; desktop installs use Systems Manager Run Command." width="1200"/>
</p>

Figure 1. What EDH owns and what the PAI Toolchain owns. The one-time setup runs along the bottom.

EDH owns the portal and its controller, the DCV connection proxy that carries the remote desktop session (Amazon
DCV), and the GPU desktops with their NVIDIA GRID driver.

The PAI Toolchain owns the AWS Batch compute, the optional Amazon EKS cluster and the job catalog. It also owns the
images in Amazon ECR, the data in Amazon S3, the logs of desktop installs and AWS Batch jobs, and the desktop budget.
In these docs, EDH-owned means created by EDH's installer, and owned by the PAI Toolchain means created by its
Terraform.

Engineers use their EDH sign-in for desktops and jobs, and their own AWS identity to install the desktop software.
EDH's controller role, the AWS role that EDH uses to start desktops and submit jobs, makes three calls into the PAI
Toolchain. It checks the desktop budget, submits AWS Batch jobs under the PAI Toolchain's submit policy, and sends
EKS jobs through its access entry, the EKS permission that lets EDH in.

The one-time setup connects the two once, with admin rights. It adds the PAI Toolchain's address range to EDH's
network and attaches the PAI Toolchain's policies to EDH's roles. The [setup runbook](setup-steps.md) explains every
step.

## GPU desktops: EDH runs them, the PAI Toolchain adds the software

<p align="center">
  <img src="../images/architecture-gpu-desktops.png" alt="Diagram of a GPU desktop. EDH's portal and controller launch it, and the DCV client connects through EDH's DCV connection proxy. The pai CLI calls Systems Manager Run Command, whose agent runs the PAI Toolchain's install stages next to EDH's GRID driver. A box owned by the PAI Toolchain holds an optional image, Amazon S3, CloudWatch and ECR." width="1200"/>
</p>

Figure 2. GPU desktops: EDH runs them, the PAI Toolchain adds the software.

EDH starts each desktop from a software stack, the OS image, and manages its GPU driver. EDH's Ubuntu 24.04 stack
with its NVIDIA GRID driver is all the PAI Toolchain needs.

From your own computer, `pai edh desktop install <desktop>` then adds the software in five stages: base packages,
Isaac Sim, Isaac Lab, containers and the pai CLI. It sends the install scripts through Systems Manager Run Command
with your own AWS identity, never through EC2 user data. A re-run skips the stages that are up to date.

The scripts run as root, so they never install a GPU driver, change the kernel or reboot
([every rule](security.md#what-the-desktop-software-may-do)). These docs run pai on your own computer, and the pai
CLI on the desktop is a second option. The figure also shows `pai edh desktop create` and `pai edh desktop connect`,
which have not run live.

## Training jobs: EDH submits them, the PAI Toolchain runs them

<p align="center">
  <img src="../images/architecture-training-jobs.png" alt="Diagram of training jobs. EDH's controller role submits jobs to the PAI Toolchain's AWS Batch queues and to the edh-jobs namespace on Amazon EKS, which admission policies guard. Jobs run on the PAI Toolchain's GPU compute and write to Amazon S3. The box owned by the PAI Toolchain also holds the job catalog, Parameter Store, ECR and CloudWatch." width="1200"/>
</p>

Figure 3. Training jobs: EDH submits them, the PAI Toolchain runs them.

You launch EDH Catalog jobs with your EDH sign-in, and EDH records you as the owner. EDH's controller role submits
them to the PAI Toolchain's AWS Batch queues under its submit policy. On an EKS cluster of the PAI Toolchain, it uses
the namespace `edh-jobs` and the access entry.

Each AWS Batch job runs with the job role of its EDH Catalog job. All EKS jobs share one role for the namespace. A
launch from the EDH portal has not run live; the [validation record](validation.md) lists every run.

## What happens when you run a job

This is the path of `pai edh run isaac-lab-ppo --watch` on AWS Batch, with the job's default preset, smoke:

1. The CLI reads from EDH, with your EDH token, the queues and job definitions that you may use. It shows the plan:
   settings, time limit and cost.
2. You confirm, or pass `--yes`.
3. The CLI asks EDH to submit the active job definition revision, with a timeout and no owner field.
4. EDH's controller role submits the job to AWS Batch under the submit policy, and takes the owner from your token.
5. AWS Batch runs the job with its job role and its image locked by digest. The job writes its run record to Amazon
   S3, then a heartbeat every minute and log parts every 5 minutes. Its log lines go to CloudWatch Logs.
6. At the end, the job writes its outputs, its metrics and the final status to Amazon S3.
7. Meanwhile, the CLI follows your job list in EDH, at most once a minute. It exits 0 when the run succeeds and 10
   when it fails.

The run recorder (`pai-run`) is a small layer in each catalog image whose job uses it. It saves the run record and
logs to Amazon S3, keeps the outputs of a failed run, and never stops a run because of its own failure
([how it works](../../catalog/job-layer/README.md)).

`pai edh runs list` and `pai edh runs show <run id>` need only your EDH sign-in. The run's result line,
`pai edh runs logs` and `pai edh runs artifacts` also need your own AWS credentials
([what works with which identity](../training-jobs.md#what-works-with-which-identity)). On a desktop, an optional
read-only policy on EDH's desktop role can stand in for them (runbook step OP-I4). That has not run live.

## What each folder of edh-on-aws does

[`infra/`](../../infra/) is the main Terraform folder. It reads EDH's settings, creates the PAI Toolchain's resources
and writes the setup runbook into `infra/build/`. You apply it with AWS admin rights. It creates
[the guardrail](../../infra/guardrail.tf), the deny-only policy for EDH's roles, and uses
[`modules/catalog-iam/`](../../modules/catalog-iam/) to build each EDH Catalog job's job-role policy from the lock.

[`operator/`](../../operator/) holds the changes on EDH's side. You apply it once, with admin rights on EDH's side. It
adds the PAI Toolchain's address range to EDH's network and attaches the PAI Toolchain's policies, the guardrail
among them, to EDH's roles.

[`desktop/`](../../desktop/) holds the install scripts and their renderer: you render the scripts, and
`pai edh desktop install` sends them. [`containers/`](../../containers/) shows how to run the PAI Toolchain's training
images on a desktop. `infra/` creates their read-only ECR pull policy, and the runbook attaches it. Two desktop
folders are optional and have not run live: [`images/`](../../images/), a desktop image with the software
preinstalled, and [`env/`](../../env/), a shared pai CLI in `/apps`.

[`catalog/`](../../catalog/) is the job catalog: the EDH Catalog jobs, pipelines, schemas and the compiled lock. Your
team adds its own jobs there. [`catalog/job-layer/`](../../catalog/job-layer/) is the run recorder, which goes into
each catalog image whose job uses it when you lock the images. [`eks/`](../../eks/) and
[`modules/eks-front-door/`](../../modules/eks-front-door/) connect one EKS cluster of the PAI Toolchain to EDH. You
apply them once per cluster, and only if you use EKS.

The [`pai edh` commands](../../../pai/edh/) cover sign-in, desktops, the catalog and runs, the admin commands and the
doctor, and you run them on your own computer. [`tests/newcomer/`](../../tests/newcomer/) is the newcomer test: it
replays an engineer's start on a fresh Ubuntu 24.04 computer, to check a deployment.

With a team, the runbook names an owner for each step
([who usually does which step](setup-steps.md#with-a-team-who-usually-does-which-step)).

## Design rules

- **The PAI Toolchain never writes what EDH owns.** Its Terraform reads EDH's settings and creates only its own
  resources. Every change on EDH's side is a runbook step that you apply yourself, mostly with
  `edh-on-aws/operator`. [`tests/test_edh_ownership_boundary.py`](../../../tests/test_edh_ownership_boundary.py)
  checks that no other Terraform folder makes such a change.
- **Each step is verified by its effect, not by a checkbox.** `pai edh doctor --aws` and
  `pai edh admin bundle verify --aws` read the result. The second has not run live.
- **The EDH admin sign-in stays on your computer.** It lasts 8 hours, cannot be renewed and never goes to Secrets
  Manager. Keep it out of CI, and run `pai edh logout --role operator` when you are done.
- **Private by default.** The PAI Toolchain's subnets get no public IP address and no internet gateway route. TLS
  verification is always on, and an EKS cluster needs its private API endpoint on.
- **You act with your own identity.** Installs use your own AWS identity, never the desktops' shared role, and jobs
  run under your EDH sign-in.
- **Software is versioned.** Install stages carry revisions, and jobs run images locked by digest: one exact image
  version each.

## Words used in these docs

- **Access entry**: the EKS permission that lets EDH's controller role into an EKS cluster of the PAI Toolchain. EKS
  jobs get their AWS role through Pod Identity, and admission policies check each job.
- **Adoption values**: values only you can supply, such as a dataset or a model archive.
- **Batch user list**: the EDH users who may use EDH's Batch pages and API, set as the `AllowedUsers` overlay
  (runbook step OP-C5). It matters only on clusters shared with users outside the PAI Toolchain.
- **Capacity fallback**: trying the next instance size when AWS has no capacity for yours.
- **Client allow-list**: the prefix list of address ranges that may reach EDH's portal and desktops.
- **Components**: Isaac Lab and GR00T, each with its AWS Batch compute.
- **Controller role**: the AWS role that EDH uses to start desktops and submit jobs.
- **Desktop availability**: workday hold, a weekday time window and the default; on-demand, running only when
  started; or reserved, on a capacity reservation that is billed around the clock.
- **Desktop image**: an image with the software inside, built by a bake. A rollover keeps the previous image (N-1)
  for rollback.
- **Desktop role**: the machine role that every desktop shares, which is why pai never installs with it.
- **Desktop software**: the install scripts (SSM Command documents) and their stages: base, Isaac Sim, Isaac Lab,
  containers and the pai CLI. The smoke test (`--smoke --accept-eula`) is a short self-test after the install.
- **Doctor**: `pai edh doctor`, a read-only check that prints a fix for each failure.
- **EDH admin sign-in**: the 8-hour EDH admin token from `pai edh login --role operator`, also called the operator
  token.
- **EDH Catalog job**: a ready-made job that engineers start with `pai edh run`. Its preset is its size: smoke is a
  short test, full a real run.
- **Foundation**: the PAI Toolchain's base layer (`foundation/infra`): buckets, image repositories, roles and, with
  EDH, a borrowed network.
- **Front door**: the CLI's word for training through EDH, on AWS Batch (the Batch front door) or on your EKS cluster
  (the EKS front door).
- **Guardrail**: a deny-only policy that keeps EDH's account-wide roles off the PAI Toolchain's tagged resources.
- **Image lock**: the exact image versions, locked by digest, that EDH Catalog jobs run. It lives in
  `catalog-images.auto.tfvars.json`, which is never committed.
- **Install permission**: the desktop user policy `pai-<environment>-edh-<cluster_id>-desktop-user` (runbook step
  OP-A1). It lets one AWS identity send the install scripts, and nothing else.
- **Kill switch**: `quota = { gpus = 0 }` on EKS. No new EDH job gets a GPU, and running jobs keep running until
  their deadline.
- **Overlay**: your team's own EDH Catalog jobs, kept in your fork with their compiled list, the team's lock.
- **Owner scope**: each engineer installs only on their own desktops. It needs IAM Identity Center.
- **Project**: either the EDH desktop project (default `pai`) or the PAI Toolchain's `project_name` (default
  `physical-ai`). Say which.
- **Readiness**: whether an EDH Catalog job can run here, and why not. Drift means that it was deployed from another
  catalog version.
- **Run recorder**: `pai-run`, also called the job layer or run contract. It saves the run record, logs and outputs,
  even when a job fails.
- **Run record, run id**: what pai saves about a run, and the run's name, printed at the start.
- **Secondary CIDR**: the PAI Toolchain's address range inside EDH's network, in the default topology `edh_vpc`. The
  topology `peered` joins a separate network instead.
- **Setup runbook**: the files that each apply of `edh-on-aws/infra` writes into `edh-on-aws/infra/build/`, also
  called the bundle. Its steps carry ids such as OP-I1. Never commit it.
- **Shared environments**: an optional pai CLI that all desktops share from `/apps` (`module load pai`). The install
  already puts pai on each desktop.
- **Site file**: your desktop-software settings, kept outside the repository.
- **Software stack**: the OS image a desktop starts from, with its VDI profile. EDH's default Ubuntu 24.04 stack is
  enough, and the PAI Toolchain's own GPU stacks are optional.
- **TLS pin**: the fingerprint of EDH's self-signed portal certificate, so that pai trusts that portal. A CA bundle,
  your company's CA file, serves a portal certificate from a private CA instead.
- **Token**: the scoped API token that pai keeps and renews. It calls only what pai needs.
