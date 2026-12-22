# Bring your own job into the catalog

Status (2026-12-21): tested live ([validation status](../README.md#validation-status)). The example ran live:
validate, compile, deploy and a smoke run.

## What you get

Your own catalog entry, with its own defaults, presets and price, that everyone on your EDH (Engineering
Development Hub) cluster can run like a built-in entry. In the live test, the example entry's smoke run ran for
42 s on one GPU.

## When your own entry is worth it

The job catalog is the list of ready-made jobs that you run through EDH. Each entry has typed settings, presets, a
price estimate and its own job role, so nobody writes job definitions or IAM policies.

For a one-off change, pass a flag to a built-in entry, for example
`pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0`. Write your own entry when you repeat a job and want it
reviewed, with its own defaults, presets and price for everyone.

You add your own entries in an **overlay**: a folder of YAML files in your fork. No PAI code change, no EDH change
and no new setup step are needed. When you work alone, you do all six steps yourself, which is normal.

This page walks through one example: a UR10 arm reach entry, derived from the built-in `isaac-lab-ppo` entry. Run
the commands from the root of your clone.

## 1. Write the overlay

Create this folder at the root of your clone:

```text
team-catalog/
├── overlay.yaml
└── entries/
    └── isaac-lab-ppo-ur10-reach.yaml
```

`overlay.yaml` declares the overlay. This one disables no built-in entry, and adds no image and no read scope:

```yaml
apiVersion: pai.edh/job-catalog-v1
kind: Overlay
disable: []
images: {}
scopes: {}
```

`entries/isaac-lab-ppo-ur10-reach.yaml` derives the new entry from the built-in Isaac Lab entry. It changes only the
defaults of two settings:

```yaml
# A team entry: the built-in Isaac Lab PPO entry with the UR10 arm reach task as its default.
apiVersion: pai.edh/job-catalog-v1
kind: Workload
id: isaac-lab-ppo-ur10-reach
extends: isaac-lab-ppo
version: 1
title: Isaac Lab PPO on the UR10 arm (reach), 1 GPU
summary: Thousands of UR10 arms learn to reach target poses with PPO in Isaac Lab.
maturity: experimental
maturity_note: A team overlay entry.
enabled_by_default: true
settings:
  task: {default: Isaac-Reach-UR10-v0}
  max_iterations: {default: 1000}
```

The new entry inherits everything else from its parent: the image, the resources, the presets, the outputs and the
policy. An overlay entry cannot reuse a built-in id, so derive it with `extends`. Inheritance follows three rules:
maps merge, lists replace, and a backend set to `false` is removed.

## 2. Validate and compile

```bash
pai edh catalog validate --overlay team-catalog    # tested live
pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json    # tested live
```

`validate` prints `ok`, or each problem with its file, line and JSON pointer.

`compile` writes the team's lock: the built-in entries plus your entries, minus the disabled ones. It prints `wrote`
with the path and the digest of the lock. Commit the lock with the overlay.

Raise an entry's `version` whenever you change more than its texts, such as its title, summary or help. The
compiler refuses a changed entry with the same version.

## 3. Lock a new image (not tested live)

This step is only for an entry with a new image key under `images:` in `overlay.yaml`. The example reuses its
parent's image, so skip this step.

For a new image, push it to Amazon ECR first. Then add the run recorder, the small layer that saves each run's
record, logs and outputs, and record the exact image version:

```bash
pai edh admin catalog images <entry id> --lock team-catalog/catalog.lock.json --project-name <project_name> --build --write-lock    # not tested live
```

`--lock` points the command at the team's lock, so it knows your entry. The command does not read
`PAI_EDH_CATALOG_LOCK` from step 5.

## 4. Deploy

Add the team's lock to `edh-on-aws/infra/terraform.tfvars`, the variable file from your setup:

```hcl
catalog_lock_path = "/path/to/team-catalog/catalog.lock.json"
```

Then apply. If your variables live in another file, add `-var-file=<your var file>`.

```bash
terraform -chdir=edh-on-aws/infra apply    # tested live
```

For this entry, the plan adds 4 resources and changes 2. It adds the job definition, the job role and its policy,
and the entry's settings parameter. It changes the catalog parameter and the lock record.

No EDH change is needed, because the submit policy already covers every job definition of your deployment.

## 5. Point the CLI at the team's lock

Set the lock for your shell:

```bash
export PAI_EDH_CATALOG_LOCK=/path/to/team-catalog/catalog.lock.json    # tested live
```

To keep it, set `edh.catalog.lock` in `config.json` instead, relative to the folder of `config.json` (not tested
live). A configured lock that does not exist is an error, never a silent fallback to the built-in catalog.

## 6. Find it and run it

```bash
pai edh catalog    # tested live
pai edh run isaac-lab-ppo-ur10-reach --dry-run    # tested live
pai edh run isaac-lab-ppo-ur10-reach --yes    # tested live
pai edh runs show <run id>    # tested live
```

`pai edh catalog` lists the new entry next to the built-in ones, ready on AWS Batch and with its price. An excerpt
of its table:

```text
ENTRY                     CATEGORY    BATCH         EKS           SMOKE COST  MATURITY
isaac-lab-ppo             training    ready         not deployed  ~$1.15      preview
isaac-lab-ppo-ur10-reach  training    ready         not deployed  ~$1.15      experimental
```

The dry run shows the plan and sends nothing. Without `--preset`, the entry's default preset runs: `smoke`, with
256 environments and 10 iterations. `--preset full` trains with the entry's own defaults: `Isaac-Reach-UR10-v0` and
1000 iterations.

`--yes` submits without a question and prints the run id. In the live test, the smoke run ran for 42 s, and its
result was `iteration 9/10, mean reward -1.60`.

<!-- screenshot: catalog-onboarding-portal-job.png -->
> **Screenshot to come:** The EDH portal's AWS Batch jobs list, with your Succeeded `isaac-lab-ppo-ur10-reach` job.

## Check the lock in CI (not tested live)

This command fails when the committed lock is out of date, and writes nothing:

```bash
pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json --check    # not tested live
```

## Tested

On 2026-12-21, on a test deployment with EDH 26.11.0 and AWS Batch on one `g6e.4xlarge` (one NVIDIA L40S):

- `validate` printed `ok`, and `compile` wrote the lock.
- The apply added 4 resources and changed 2.
- `pai edh run isaac-lab-ppo-ur10-reach --yes` (smoke preset) succeeded after 42 s of runtime, with the result
  "iteration 9/10, mean reward -1.60". It uploaded `model_0.pt`, `model_9.pt` and its `params/` to the run's
  outputs.
- The [newcomer test](../tests/newcomer/README.md) repeats steps 1, 2 and 5 and the dry run of step 6 on a fresh
  Ubuntu 24.04 computer, without AWS credentials.

Not covered: step 3, the CI check, `edh.catalog.lock` in `config.json`, and overlay entries on EKS.

## Next

- [The entry format and team overlays](../catalog/README.md)
- [Deploy an entry](training-jobs.md#deploy-an-entry)
- [Train a UR10 arm to reach](tutorials/train-ur10-reach.md)
