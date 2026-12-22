# EDH integration for the Physical AI Toolchain

[Engineering Development Hub (EDH)](https://github.com/awslabs/engineering-development-hub) gives engineering teams
DCV GPU desktops, directory sign-in, shared storage, budgets and a governed path to AWS Batch and Amazon EKS inside
their own AWS account. This component brings the Physical AI Toolchain (PAI) onto that foundation: engineers sign in
with their EDH credentials, work in Isaac Sim and Isaac Lab on EDH desktops, and run Isaac Lab, GR00T, Isaac Lab
Arena and Cosmos workloads as jobs that EDH submits on their behalf. EDH itself is not modified.

That makes EDH a natural fit for industrial and enterprise customers. Teams that already run CAD, CAE, HPC and
simulation on EDH take on Physical AI in the same governed environment instead of standing up a second platform:
engineers keep one sign-in and one place to work, administrators keep one set of controls and one bill, and because
EDH stays unmodified, the integration follows EDH upgrades without a fork.

- **One sign-in, no AWS keys.** Engineers run and follow GPU jobs with their EDH credentials alone.
- **A walking humanoid in 33 minutes for $2.41.** Full Isaac Lab training of a Unitree G1 policy on a single L40S.
- **Isaac Sim 6.2 and Isaac Lab 3.0 on a GPU desktop with one command.**
- **A new robot video from one prompt for $3.47.** Cosmos 3 Nano generates 189 frames at 720p from a real UR3 clip.
- **Zero changes to EDH.** Upgrade EDH on its own schedule; the integration follows.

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
