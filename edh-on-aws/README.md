# EDH integration for the Physical AI Toolchain

[Engineering Development Hub (EDH)](https://github.com/awslabs/engineering-development-hub) gives engineering teams
DCV GPU desktops, directory sign-in, shared storage, budgets and a governed path to AWS Batch and Amazon EKS inside
their own AWS account. This component brings the Physical AI Toolchain (PAI) onto that foundation: engineers sign in
with their EDH credentials, work in Isaac Sim and Isaac Lab on EDH desktops, and run Isaac Lab, GR00T, Isaac Lab
Arena and Cosmos workloads as jobs that EDH submits on their behalf. EDH itself is not modified.

That makes EDH a natural fit for industrial and enterprise customers. Teams that already run CAD, CAE, HPC and
simulation work on EDH can now take on Physical AI workloads in the same environment, with the same desktops,
identities, storage and budgets.

PAI deploys into EDH's VPC, never writes EDH-owned resources and protects its own with a deny-only guardrail. A job
catalog compiles into Batch job definitions and EKS job profiles; `pai edh run` submits through EDH's API, and
admission policies shape every EKS Job. A wrapper in each image records status, logs and outputs in S3. Teams also
gain EDH's shared `/apps` and `/data` file systems on EFS or FSx, Active Directory or LDAP sign-in, DCV session
sharing for working together, and an OpenPBS scheduler for large simulation sweeps.

- **GPU desktops.** `pai edh desktop install` installs the NVIDIA driver, Isaac Sim 6.2, Isaac Lab 3.0 and the `pai`
  CLI onto a running EDH desktop through SSM Run Command, from the engineer's workstation. The desktop's owner keeps
  full control of the instance.
- **Jobs on AWS Batch and Amazon EKS.** Isaac Lab PPO training (G1 humanoid, UR10 arm), GR00T N1.7 fine-tuning,
  Isaac Lab Arena evaluation and Cosmos 3 Nano video generation run as catalog jobs, with their cost shown before
  submission. Teams add their own entries on top of the built-in catalog.
- **Run records.** Status, logs, metrics and outputs of every run are kept in S3 and read back with `pai edh runs`.
- **Cost.** On one NVIDIA L40S at On-Demand prices, a full G1 walking training costs about $2.41 and a Cosmos 3 Nano
  clip (189 frames at 1280×720) about $3.47; `pai edh run` prints the estimate before it submits.
- **Not yet covered.** Pipelines on EKS, Cosmos on Batch and Cosmos 3 Super, desktop pools on capacity reservations,
  live tests of session sharing and of the shared `/apps` environment for the `pai` CLI, and an integration with OSMO.

## Architecture

<img src="docs/images/architecture-overview.png" alt="One AWS account and Region. EDH owns the portal load balancer, the controller, the DCV connection proxy and the GPU desktops. PAI owns AWS Batch, Amazon EKS, the job catalog, Amazon S3, Amazon ECR, CloudWatch and AWS Budgets. Engineers reach desktops and jobs with their EDH sign-in; desktop installs use Systems Manager Run Command." width="1100"/>

The overview separates what EDH owns from what PAI owns. Engineers use their EDH sign-in for desktops and jobs; the
installer applies the few EDH-side changes once. The [architecture reference](docs/reference/architecture.md) details
the desktop and job paths.

## Quickstart

Connecting PAI to an EDH cluster is a one-time task for an administrator; the [one-time setup](docs/one-time-setup.md)
walks through it and ends with a first job and a working desktop. After that, an engineer needs Python 3.10 or later,
the portal URL, the cluster id and, while EDH serves its default self-signed certificate, the certificate's SHA-256
fingerprint.

```bash
GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://github.com/aws-samples/sample-the-physical-ai-toolchain-on-aws.git
cd sample-the-physical-ai-toolchain-on-aws && python3 -m venv .venv && source .venv/bin/activate && pip install -e .

pai edh login --user <user> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>
pai edh doctor
pai edh catalog
pai edh run gpu-check --yes --watch
pai edh runs show <run id>
```

EDH credentials are enough to run and follow jobs, because EDH submits them on the engineer's behalf. AWS credentials
are needed to read logs and outputs from S3, to install desktop software and for the setup itself; when they are
present, export EDH's Region first, since the CLI otherwise falls back to `us-east-2` from `config.json`. Engineers on
single sign-on use an API token instead of a password. The [newcomer test](tests/newcomer/README.md) replays this
sequence on a fresh Ubuntu 24.04 instance.

## Appendix: documentation

- [One-time setup](docs/one-time-setup.md): connecting PAI to an EDH cluster, from the Terraform roots to the first
  job and desktop.
- [Onboarding](docs/onboarding.md): signing in, tokens and their renewal, adding and removing engineers.
- [GPU desktops](docs/gpu-desktop.md): installing and updating the desktop software, availability options and cost.
- [Training jobs](docs/training-jobs.md) and [jobs on EKS](docs/run-on-eks.md): running, following and retrieving
  catalog jobs on both backends, including the persistent Cosmos server for demos.
- [Tutorials](docs/tutorials/README.md): one walkthrough per catalog entry with the results of the live runs, and the
  [GR00T example on UR3 data](docs/example-ur3-arm.md).
- [Custom catalog entries](docs/catalog-onboarding.md): adding a team's own jobs to the catalog.
- [Troubleshooting](docs/troubleshooting.md) and the [command reference](docs/commands.md).
- Reference: [architecture](docs/reference/architecture.md), [setup runbook](docs/reference/setup-steps.md),
  [security and identities](docs/reference/security.md), [configuration](docs/reference/configuration.md),
  [operations](docs/reference/operations.md) and the [validation record](docs/reference/validation.md), which lists
  every live result, each failure with its cause, and what has not been tested.
- Component internals: [desktop software](desktop/README.md), [job catalog](catalog/README.md),
  [run contract](catalog/job-layer/README.md), [Cosmos job image](catalog/images/cosmos3-job/README.md),
  [containers](containers/README.md), [shared environments](env/README.md),
  [desktop image](images/pai-isaacsim6/README.md) and [EDH-side Terraform](operator/README.md).
