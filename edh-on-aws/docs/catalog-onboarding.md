# Add your own EDH Catalog jobs

The job catalog lists the ready-made jobs that engineers run through EDH. Each EDH Catalog job has typed settings,
presets, a price estimate and its own job role, so nobody writes job definitions or IAM policies.

For a one-off change, pass a flag to a built-in job, for example `pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0`
as in the [UR10 reach tutorial](tutorials/train-ur10-reach.md). Add your own job when your team repeats a run and wants
it reviewed, with its own defaults, presets and price. Everyone on your EDH cluster can then run it like a built-in
job.

Your own jobs live in an overlay: a folder of YAML files in your fork. Adding one needs no change to the PAI
Toolchain's code, no change to EDH and no new setup step. If you work alone, you do all six steps yourself.

This page walks through one example, a UR10 arm reach job derived from the built-in `isaac-lab-ppo`. The
[job catalog reference](../catalog/README.md) describes the full format. Run the commands from the root of your clone.

Prerequisites:

- the `pai` CLI, signed in to EDH, as in the [Quickstart](../README.md#quickstart)
- for steps 3 and 4, AWS credentials with the rights of the [one-time setup](one-time-setup.md), and the Terraform CLI

## 1. Write the overlay

An overlay holds one file that declares it and one file per job. Create this folder at the root of your clone:

```text
team-catalog/
├── overlay.yaml
└── entries/
    └── isaac-lab-ppo-ur10-reach.yaml
```

1. Create `team-catalog/overlay.yaml`. This one disables no built-in job and adds no image and no read scope:

   ```yaml
   apiVersion: pai.edh/job-catalog-v1
   kind: Overlay
   disable: []
   images: {}
   scopes: {}
   ```

2. Create `team-catalog/entries/isaac-lab-ppo-ur10-reach.yaml`. It derives the new job from the built-in Isaac Lab
   job and changes only the defaults of two settings:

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

The new job inherits everything else from its parent: the image, the resources, the presets, the outputs and the
policy. A job in an overlay cannot reuse the id of a built-in job, which is why it derives from one with `extends`.
Inheritance follows three rules: maps merge, lists replace, and a backend set to `false` is removed.

## 2. Check the job and write the team's lock

The team's lock is the compiled catalog that Terraform and the CLI use: the built-in jobs plus yours, minus the
disabled ones.

1. Check the overlay:

   ```bash
   pai edh catalog validate --overlay team-catalog
   ```

   It prints `ok`, or each problem with its file, line and JSON pointer.

2. Write the lock:

   ```bash
   pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json
   ```

   It prints `wrote` with the path and the digest of the lock. Commit the lock together with the overlay.

Raise a job's `version` whenever you change more than its texts, such as its title, summary or help. The compiler
refuses a changed job with the same version.

## 3. Prepare a new image

Skip this step when your job reuses its parent's image, as the example does. It is only for a job with a new image
key under `images:` in `overlay.yaml`, and it has not run live yet.

Push the new image to Amazon ECR first. Then add the run recorder, the small layer that saves each run's record,
logs and outputs, and pin the exact image version:

```bash
pai edh admin catalog images <entry> \
  --lock team-catalog/catalog.lock.json \
  --project-name <project_name> \
  --build --write-lock
```

`<entry>` is your job's id. `<project_name>` is the `project_name` of your deployment, `physical-ai` by default.
`--lock` points the command at the team's lock, so that it knows your job. The command does not read
`PAI_EDH_CATALOG_LOCK` from step 5.

## 4. Deploy the job

The apply turns the team's lock into AWS resources. For this job, it adds the job definition, the job role and its
policy, and the job's settings parameter, and it updates the catalog parameter and the lock record. No EDH change is
needed, because the submit policy already covers every job definition of your deployment.

1. Edit `edh-on-aws/infra/terraform.tfvars`, the settings file from
   [step 4 of the one-time setup](one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh), and add the
   team's lock:

   ```hcl
   catalog_lock_path = "<clone path>/team-catalog/catalog.lock.json"
   ```

   `<clone path>` is the absolute path of your clone.

2. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

   If your settings live in another file, add `-var-file=<your var file>`. For this job, the plan adds 4 resources
   and changes 2.

The other settings of this apply, such as `catalog_enabled`, `catalog_adoption_values` and `catalog_secrets`, are
described in [Deploy an entry](training-jobs.md#deploy-an-entry). Team jobs on EKS have not run live yet.

## 5. Point the CLI at the team's lock

Without a team lock, `pai` uses the built-in catalog and does not know your job. Set the lock for your shell:

```bash
export PAI_EDH_CATALOG_LOCK=<clone path>/team-catalog/catalog.lock.json
```

To keep the setting, set `edh.catalog.lock` in `config.json` instead, as a path relative to the folder of
`config.json`. This has not run live yet. A configured lock that does not exist is an error, never a silent fallback
to the built-in catalog.

## 6. Run your job

1. List the catalog:

   ```bash
   pai edh catalog
   ```

   Your job appears next to the built-in ones, ready on AWS Batch and with its price:

   ```text
   ENTRY                     CATEGORY    BATCH         EKS           SMOKE COST  MATURITY
   isaac-lab-ppo             training    ready         not deployed  ~$1.15      preview
   isaac-lab-ppo-ur10-reach  training    ready         not deployed  ~$1.15      experimental
   ```

2. Check the plan of the run:

   ```bash
   pai edh run isaac-lab-ppo-ur10-reach --dry-run
   ```

   The dry run shows the plan and sends nothing. Without `--preset`, the job's default preset runs: `smoke`, with
   256 environments and 10 iterations. `--preset full` trains with the job's own defaults, `Isaac-Reach-UR10-v0` and
   1000 iterations.

3. Submit the run. `--yes` submits without a question and prints the run id:

   ```bash
   pai edh run isaac-lab-ppo-ur10-reach --yes
   ```

4. Read the run record:

   ```bash
   pai edh runs show <run id>
   ```

   In the reference deployment, the smoke run trained for 42 seconds and ended with
   `iteration 9/10, mean reward -1.60`. Its outputs hold `model_0.pt`, `model_9.pt` and `params/`.

<!-- screenshot: catalog-onboarding-portal-job.png -->

*Screenshot to come: the EDH portal's AWS Batch jobs list, with your Succeeded `isaac-lab-ppo-ur10-reach` job.*

## Keep the lock current in CI

This check fails when the committed lock is out of date, and it writes nothing. It has not run live yet.

```bash
pai edh catalog compile --overlay team-catalog \
  --out team-catalog/catalog.lock.json \
  --check
```
