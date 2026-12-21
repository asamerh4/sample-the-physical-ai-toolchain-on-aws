# Bring your own job into the catalog

The job catalog is the list of training and evaluation jobs that users run through EDH. Each entry has typed
settings, presets, a price estimate and its own job role, so users never write job definitions or IAM. A team adds
its own jobs in an **overlay**: a folder of YAML in the team's repository. No PAI code changes, no EDH change and no
new one-time-setup step are needed.

This page walks through one real example: a UR10 arm reach job derived from the built-in `isaac-lab-ppo` entry. The
format of entries and overlays is in [`catalog/README.md`](../catalog/README.md); running jobs is in
[`training-jobs.md`](training-jobs.md).

## Who does what

| Step | Who | What |
|---|---|---|
| 1 | Team member | Writes the overlay: `overlay.yaml` and one file per entry |
| 2 | Team member (or CI) | Validates the overlay and compiles the team's lock |
| 3 | PAI administrator | Only for an entry with a new image: builds and locks it |
| 4 | PAI administrator | Points `edh-on-aws/infra` at the team's lock and applies it |
| 5 | Every user | Points the CLI at the team's lock |
| 6 | Every user | Finds the entry in `pai edh catalog` and runs it |

## 1. Write the overlay

```text
team-catalog/
├── overlay.yaml
└── entries/
    └── isaac-lab-ppo-ur10-reach.yaml
```

`overlay.yaml` declares the overlay. Here it disables no built-in entry and adds no image or read scope:

```yaml
apiVersion: pai.edh/job-catalog-v1
kind: Overlay
disable: []
images: {}
scopes: {}
```

`entries/isaac-lab-ppo-ur10-reach.yaml` derives the new entry from the built-in Isaac Lab entry and changes only
the defaults of two settings:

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
policy. An overlay entry can't reuse a built-in id, so derive it with `extends`. Maps merge, lists replace, and a
backend set to `false` is removed.

## 2. Validate and compile

```bash
pai edh catalog validate --overlay team-catalog
pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json
```

`validate` prints `ok`, or findings with the file, the line and the JSON pointer. `compile` writes the team's lock:
the built-in entries plus the overlay's entries, minus the disabled ones. Commit the lock with the overlay. In CI,
`pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json --check` fails when the
committed lock is out of date. Raise an entry's `version` whenever you change it: the compiler refuses a changed
entry with the same version.

## 3. Lock a new image (only if the entry uses one)

This example reuses its parent's image, so there is nothing to do. An entry with a new image key (under `images:`
in `overlay.yaml`) needs the image pushed to ECR first. Then the PAI administrator adds the run-contract layer and
records the digest:

```bash
pai edh admin catalog images <entry id> --build --write-lock
```

## 4. Deploy (PAI administrator)

Set the team's lock in the variable file of `edh-on-aws/infra` and apply:

```hcl
catalog_lock_path = "/path/to/team-catalog/catalog.lock.json"
```

```bash
terraform -chdir=edh-on-aws/infra apply -var-file=<your var file>
```

For this entry the plan creates the job definition, the job role and its policy, and the entry's settings parameter,
and updates the catalog parameter and the lock record (4 to add, 2 to change). The EDH operator doesn't apply
anything: the front door's submit policy already covers every job definition with the deployment's prefix.

## 5. Point the CLI at the team's lock

Set `edh.catalog.lock` in `config.json` (relative to the folder of `config.json`), or set the environment variable
for one shell:

```bash
export PAI_EDH_CATALOG_LOCK=/path/to/team-catalog/catalog.lock.json
```

A configured lock that doesn't exist is an error, never a silent fallback to the built-in catalog.

## 6. Find it and run it

```bash
pai edh catalog
pai edh run isaac-lab-ppo-ur10-reach --dry-run
pai edh run isaac-lab-ppo-ur10-reach --yes
pai edh runs show <run id>
```

`pai edh catalog` lists the new entry as `ready` on Batch, with its price, next to the built-in entries:

```text
ENTRY                     CATEGORY    BATCH         EKS           SMOKE COST  MATURITY
isaac-lab-ppo             training    ready         not deployed  ~$1.15      preview
isaac-lab-ppo-ur10-reach  training    ready         not deployed  ~$1.15      experimental
```

`--dry-run` shows the entry, the backend, the locked image, the settings, the price and the exact request to EDH, and
sends nothing. Without `--preset` the entry's default preset runs, here `smoke` (256 environments, 10 iterations).
`--preset full` trains with the entry's own defaults (`Isaac-Reach-UR10-v0`, 1000 iterations).

## Tested

On 2026-12-21, on a test deployment (EDH 26.11.0, AWS Batch front door, one g6e.4xlarge with an NVIDIA L40S):

- `validate` printed `ok`, and `compile` wrote the lock.
- The apply added 4 resources and changed 2.
- `pai edh run isaac-lab-ppo-ur10-reach --yes` (smoke preset) succeeded after 42 s of runtime: "iteration 9/10,
  mean reward -1.60". It uploaded `model_0.pt`, `model_9.pt` and its `params/` to the run's outputs prefix.
