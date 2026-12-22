# Set up PAI on your EDH cluster and run your first job

Status (2026-12-21): [partly tested live](../README.md#validation-status). Every step ran on a live cluster from
2026-12-18 to 2026-12-21, except the steps marked "not tested live".

**What you get:** PAI connected to EDH, a passing `pai edh doctor --aws`, a first GPU job on AWS Batch, and a GPU
desktop with Isaac Sim and Isaac Lab. In the live test, the first job took about 10 minutes, most of it the image
pull.

You do this once, with admin rights on EDH and on the AWS account. Doing it alone is normal. PAI's Terraform,
`edh-on-aws/infra`, never changes EDH: it writes a runbook of the changes EDH needs, and you apply them.

Afterwards nobody has to run anything for PAI. You need EDH admin rights again only for new user accounts and the
optional desktop images.

```mermaid
flowchart TD
    A["Step 1: install the pai CLI"] --> B["Step 2: render the desktop software"]
    B --> C["Step 3: apply edh-on-aws/infra,<br/>PAI's resources and the runbook"]
    C --> D["Step 4: apply the EDH-side changes<br/>with edh-on-aws/operator"]
    D --> E["Step 5: runbook steps in the EDH portal<br/>and the account (not tested live)"]
    E --> F["Step 6: apply edh-on-aws/infra again,<br/>the PAI subnets"]
    F --> G["Step 7: deploy the Foundation and Isaac Lab,<br/>build the Isaac Lab image"]
    G --> H["Step 8: lock the images and apply,<br/>training through EDH"]
    H --> I["Step 9: sign in, run pai edh doctor --aws"]
    I --> J["Step 10: start a desktop in the EDH portal"]
    I --> K["Steps 11 and 12: run jobs while it starts"]
    J --> L["Step 13: install Isaac Sim and Isaac Lab<br/>on the desktop"]
```

## Before you start

You need:

- EDH 26.11.x (tested with 26.11.0) in the AWS account and Region where PAI runs. Its install has finished: the SSM
  parameter `/edh/<cluster_id>/cdk_completed` is `true`. DCV high scale is on (the installer default), and your
  network is on EDH's client allow-list, the prefix list `<cluster_id>-Clients-IP_V4`.
- Admin rights on EDH and on the AWS account. Your first EDH admin account comes from EDH's installer: see
  [EDH's documentation](https://github.com/awslabs/engineering-development-hub).
- Python 3.10 or later with venv, git, Terraform 1.10 or later and AWS CLI v2 on your computer. The Terraform
  folders accept 1.9, but the state backend of step 4 needs 1.10. For the Isaac Lab image, an NVIDIA NGC API key
  ([Isaac Lab guide, Step 2](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-2-store-ngc-api-key)).
- Enough On-Demand vCPU quota for G and VT instances, for the desktops and the training jobs.
- A free address range for PAI: a /16 to /24 that overlaps no range of EDH's network. `10.0.0.0/16`, `10.1.0.0/16`
  and `100.64.0.0/16` are always refused.

Isaac Sim shows NVIDIA's Omniverse license at its first start. Review it before several people use Isaac Sim.

> **Warning:** Does a PAI Foundation, the base layer of buckets, image repositories and roles, already run in this
> account in its default `create` network mode? Then stop and decide first. In the code's words, "switching a
> deployed Foundation from create to existing removes its own VPC".
>
> Also skip Step 1 of the Isaac Lab guide: it deploys the Foundation with its defaults. Step 7 below deploys it on
> EDH's network instead.

## Choose the identity that installs desktop software

**Decide which AWS identity installs the desktop software.** `pai edh desktop install` sends PAI's install scripts
with your own AWS identity. It refuses an EC2 instance role (exit 3).

- Give the install permission (the PAI desktop user policy) to a separate, narrow identity: an IAM Identity Center
  permission set, or an IAM role with no other `ssm:SendCommand` grant.
- Never give it to your admin identity or to the identity that applies `edh-on-aws/infra`. On an identity with
  other Systems Manager or EC2 rights, it limits nothing. On the Terraform identity, it blocks the next apply that
  updates the desktop software.
- Step 5 attaches it. The live test does not record which identity ran the install.

[The identities you need](reference/security.md#the-identities-you-need) explains the reasons.

## Install the pai CLI

1. Clone the repository, and install the CLI in a virtual environment.

   ```bash
   # tested live
   GIT_LFS_SKIP_SMUDGE=1 git clone --depth 1 https://github.com/aws-samples/sample-the-physical-ai-toolchain-on-aws.git
   cd sample-the-physical-ai-toolchain-on-aws
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e .
   ```

   In the live test, the install took 31 seconds. Run every later command from this folder. In a new terminal, run
   `source .venv/bin/activate` here again.

   Then tell pai EDH's Region. Otherwise pai uses `us-east-2`, the Region in the committed `config.json`.

   ```bash
   export AWS_DEFAULT_REGION=<region>   # not tested live; add it to your shell profile too
   ```

## Get the portal certificate pin

While EDH uses its own self-signed certificate, pai trusts the portal by the certificate's fingerprint, the pin.
The site file in step 2 and your sign-in in step 9 need it. With a trusted portal certificate, skip this section.

In the EC2 console, open EDH's portal load balancer: the SSM parameter
`/edh/<cluster_id>/configuration/LoadBalancerArn` names it. Its listener on port 443 shows the certificate's ARN
(not tested live). Then print the pin:

```bash
pai edh admin tls-pin --from-acm arn:aws:acm:<region>:111122223333:certificate/<id>   # not tested live
```

The first line it prints is the pin, 64 hexadecimal characters. After step 3, the `cli_settings` output of
`edh-on-aws/infra` also shows this command with the real ARN (not tested live).

## Create PAI's resources next to EDH

2. Render the desktop software. Copy the example site file, your desktop-software settings, to a place outside the
   repository, for example `~/pai-site.json`. Then fill it in:

   ```bash
   cp edh-on-aws/desktop/site.example.json ~/pai-site.json   # tested live
   ```

   | Key | Your value |
   |---|---|
   | `cluster_id` | Your EDH cluster id |
   | `document_prefix` | `<project_name>-<environment>-edh-<cluster_id>-desktop-`, by default `physical-ai-dev-edh-<cluster_id>-desktop-` |
   | `settings_parameter` | `/<project_name>/edh/desktop-software`, by default `/physical-ai/edh/desktop-software` |
   | `pai_cli.repository`, `pai_cli.commit` | Where the desktop gets its `pai`: an https URL without credentials, such as the one you cloned, and a full commit (`git rev-parse HEAD`) |
   | `edh.endpoint`, `edh.tls_pin_sha256`, `edh.region` | Your portal URL, the pin and EDH's Region |

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json   # tested live
   ```

   It prints one line per document and writes the documents into `edh-on-aws/desktop/build/`.
   [The site file](../desktop/README.md#the-site-file) explains every key.

3. Fill in the settings of `edh-on-aws/infra`, then apply it.

   ```bash
   cp edh-on-aws/infra/terraform.tfvars.example edh-on-aws/infra/terraform.tfvars   # tested live
   ```

   In `terraform.tfvars`:

   - Replace the five placeholders: `aws_region`, `edh_cluster_id`, `pai_secondary_cidr` (your free range),
     `desktop_budget_limit_usd` and `budget_alert_emails`.
   - Set `enable_desktop_software = true` and `enable_batch_front_door = true`. Both are off by default.
   - Set `acknowledge_edh_vpc_lifecycle = true` if EDH's installer created the VPC (its Name tag is
     `<cluster_id>-VPC`). Then always remove PAI before you uninstall EDH.

   ```bash
   terraform -chdir=edh-on-aws/infra init    # tested live
   terraform -chdir=edh-on-aws/infra apply   # tested live
   ```

   The apply creates only PAI's own resources. It writes the runbook itself, to
   `edh-on-aws/infra/build/<prefix>-<cluster_id>.bundle.md`, so `pai edh admin bundle render` is not needed.
   `<prefix>` is `<project_name>-<environment>`, by default `physical-ai-dev`.

   Warnings such as "Bundle step OP-N1 pending" are expected: the next steps do them.

Git ignores `terraform.tfvars` and `edh-on-aws/infra/build/`, and the site file lives outside the repository. Keep
them out of Git, because they hold your account's values.

## Apply the EDH-side changes

4. Make the EDH-side AWS changes in the EDH-side Terraform folder, `edh-on-aws/operator`. They add PAI's address
   range to EDH's network, attach the guardrail to EDH's roles, and attach PAI's policies for jobs and desktops.

   ```bash
   cd edh-on-aws/operator
   cp backend.tf.example backend.tf   # once; fill in your state bucket, Region and cluster id (not tested live)
   cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json   # tested live
   terraform init                     # tested live
   terraform plan                     # tested live; review: only the runbook's steps appear
   terraform apply                    # tested live
   cd ../..
   ```

   The guardrail is a deny-only policy that stops EDH's account-wide roles from changing PAI's tagged resources.
   Step 9 checks the result with `pai edh doctor --aws`. The step-by-step check, `pai edh admin bundle verify --aws`,
   is not tested live.

5. Do the runbook's remaining steps by hand: three required ones and the recommended install identity (not tested
   live). Open the runbook, `edh-on-aws/infra/build/<prefix>-<cluster_id>.bundle.md`. Each of its steps names your
   exact values and how to check it.

   | Runbook step | What you do |
   |---|---|
   | Create the PAI directory groups; give each engineer an EDH user (OP-C6) | In the EDH admin portal, create the group `pai-users` and add your own EDH user to it |
   | Create the PAI desktop project, link the desktop budget and attach EDH's Ubuntu 24.04 stack (OP-C4.1) | Under Admin > Projects, create the EDH desktop project `pai` for the group `pai-users`, with the budget `<prefix>-edh-desktops`; add EDH's Ubuntu 24.04 stack |
   | Activate the cost-allocation tags (OP-A2) | Run the `aws ce` command that the runbook prints, in the payer account |
   | Give engineers their own AWS identity (recommended) (OP-A1) | Attach the PAI desktop user policy to your install identity; the runbook prints the exact command |

   The runbook's other steps are recommended or optional, such as a trusted portal certificate (OP-C1) or the
   decision on desktop screenshots (OP-C9). A few apply only in some setups, for example when VPC Block Public Access
   is on; the runbook says when. In step 9, `pai edh doctor` checks the project, its stack and its budget.

   <!-- screenshot: one-time-setup-portal-projects.png -->
   > **Screenshot to come:** The EDH admin portal at Admin > Projects, with the `pai` desktop project, its group, budget and Ubuntu 24.04 stack.

6. Apply PAI's resources again.

   ```bash
   terraform -chdir=edh-on-aws/infra apply   # tested live
   ```

   Now that EDH's network has PAI's range and the guardrail is attached, the apply creates the PAI subnets. It also
   releases them to the Foundation.

## Deploy the training components on the PAI network

7. Deploy the Foundation on the PAI network, then Isaac Lab with AWS Batch, and build the Isaac Lab image. The live
   test deployed Isaac Lab and GR00T together.

   ```bash
   terraform -chdir=edh-on-aws/infra output pai_network   # not tested live
   ```

   Its `foundation_tfvars` field holds two lines: `network_mode = "existing"` and
   `existing_network_release_parameter`, by default `/physical-ai/edh/network-release`. Pass both before the
   Foundation's first apply:

   ```bash
   # tested live
   terraform -chdir=foundation/infra init
   terraform -chdir=foundation/infra apply -var="aws_region=<region>" -var="network_mode=existing" -var="existing_network_release_parameter=/physical-ai/edh/network-release"
   terraform -chdir=isaac-lab-on-aws/infra init
   terraform -chdir=isaac-lab-on-aws/infra apply -var="aws_region=<region>" -var="enable_batch=true"
   ```

   Then build the Isaac Lab image with AWS CodeBuild, as
   [Step 4 of the Isaac Lab guide](../../isaac-lab-on-aws/batch-rl-training-guide.md#step-4-build-the-training-container)
   shows. The build needs your NGC API key, stored as in Step 2 of that guide. Use EDH's Region wherever the guide
   says `us-east-2`, and stop after its Step 4: step 8 below replaces the guide's job definition and job steps.

   Keep the same `project_name` and `environment` everywhere (by default `physical-ai` and `dev`). Isaac Lab alone
   serves `gpu-check` and `isaac-lab-ppo`. For the [UR3 arm example](example-ur3-arm.md), also deploy
   `isaac-gr00t-on-aws/infra` with `enable_batch = true`.

## Turn on training through EDH

8. Lock the images of the catalog entries, the ready-made jobs. Then deploy their job definitions. Lock only after
   the images are in Amazon ECR.

   ```bash
   pai edh admin catalog images gpu-check isaac-lab-ppo --project-name physical-ai --build --write-lock   # tested live
   terraform -chdir=edh-on-aws/infra apply                                                              # tested live
   ```

   The first command adds the run recorder, the small layer that saves each run's record, logs and outputs, to each
   image. It writes the image lock, the exact image versions your jobs run, to
   `edh-on-aws/infra/catalog-images.auto.tfvars.json`; never commit it.

   `--project-name` is your PAI `project_name` (default `physical-ai`); pai does not read it from your settings.
   With GR00T deployed, also name `gpu-check-gr00t` and `gr00t-n17-finetune`.

   The apply creates a job queue for each component and a job definition for each entry whose image is locked. If an
   entry is missing later, `pai edh catalog` says why, and [Deploy an entry](training-jobs.md#deploy-an-entry) fixes
   it.

## Sign in and check the whole setup

9. Sign in with your own EDH user, then check everything. If your account still has its initial password, change it
   in the portal first: My Account > Change my password.

   ```bash
   pai edh login --user <you> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>   # tested live
   pai edh doctor --aws                                                                            # tested live
   ```

   `login` asks for your EDH password and remembers the user, portal, cluster and pin. Next time, `pai edh login` is
   enough, and you need no `pai edh init`. The `cli_settings` output of `edh-on-aws/infra` shows the portal URL as
   `PAI_EDH_ENDPOINT` (not tested live).

   In the live test, 29 checks of `doctor --aws` passed. Each failing check prints its fix, and the doctor exits 0
   when no check fails.

## Start a desktop, and run your first jobs while it starts

10. Create your desktop in the EDH portal, under My Virtual Desktops (tested live). Choose the EDH desktop project
    `pai`, EDH's Ubuntu 24.04 stack and a g6e or g7 size
    ([all the choices](gpu-desktop.md#create-your-desktop-in-the-edh-portal)). EDH then sets up the desktop; the
    install in step 13 waits up to 45 minutes for that.

    <!-- screenshot: 01-portal-desktops.png -->
    > **Screenshot to come:** The EDH portal's My Virtual Desktops page, with a running G7 desktop and its Connect button.

11. Run your first job while the desktop starts.

    ```bash
    pai edh catalog                  # tested live
    pai edh run gpu-check --watch    # tested live
    pai edh runs list                # tested live
    pai edh runs show <run id>       # tested live
    ```

    `pai edh run` shows the plan and its price, and asks before it submits. In the live test, `gpu-check` waited
    about 1 minute for a GPU, pulled its image in 7.5 to 8.5 minutes and exited 0 when it succeeded.

    Use the run id that it printed for `runs show`. With your AWS credentials, `runs show` also prints the result:
    "GPU NVIDIA L40S, CUDA 12.8".

12. Train a real policy, to check the outputs end to end.

    ```bash
    pai edh run isaac-lab-ppo --task Isaac-Reach-UR10-v0 --preset full --max-iterations 1000 --watch   # tested live
    pai edh runs artifacts <run id>                                                                  # tested live
    ```

    In the live test, the training ran for 9 min 26 s after the image pull and cost about $0.85. `runs artifacts`
    needs your own AWS credentials and lists the trained policy, `model_999.pt`.

    Do not try `Isaac-Lift-Cube-Franka-v0` here: it failed live in the catalog image.
    [Train a UR10 robot arm to reach targets](tutorials/train-ur10-reach.md) explains the results.

## Install Isaac Sim and Isaac Lab on your desktop

13. When the portal shows the desktop as Running, install the PAI software from your computer. Use your install
    identity and the desktop's name from the portal
    ([how to switch identities](gpu-desktop.md#install-the-pai-software)):

    ```bash
    pai edh desktop install <desktop>   # tested live
    ```

    It waits for EDH's own setup if needed. In the live test, the Isaac Sim stage took about 6 minutes, and a re-run
    that changed nothing took under 2 minutes.

    The install also puts `pai` on the desktop, where `pai edh login` needs no flags.

## Add the optional parts later

Each part can be added later without redoing the others.

| Part | Page | Status |
|---|---|---|
| Teammates | [Add a teammate](onboarding.md#add-a-teammate) | Not tested live |
| GR00T N1.7 fine-tuning on UR3 arm demonstrations | [UR3 arm example](example-ur3-arm.md) | Smoke run tested live |
| Isaac Lab Arena evaluation, with its own images | [Build the Arena images once](tutorials/score-g1-in-arena.md#build-the-arena-images-once) | The jobs tested live; the image build not |
| Your team's own catalog entries | [Bring your own job](catalog-onboarding.md) | Tested live |
| Jobs on your Amazon EKS cluster | [Connect your EKS cluster](run-on-eks.md#connect-your-eks-cluster-once) | Tested live once |
| Team settings in your fork (`pai edh init`) | [Settings and choices](reference/configuration.md) | Not tested live |
| Reserved desktops | [Reserved desktops](reference/operations.md#reserved-desktops-and-their-reservations) | Not tested live |
| Containers on desktops | [PAI containers](../containers/README.md) | Not tested live |
| A shared `pai` for every desktop in `/apps` | [Shared environments](../env/README.md) | Not tested live |
| PAI GPU stacks and baked desktop images | [Desktop image](../images/pai-isaacsim6/README.md) | Not tested live |
| Owner-only installs (needs IAM Identity Center) | [What the desktop software may do](reference/security.md#what-the-desktop-software-may-do) | Not tested live |

## If a step fails

| What you see | What to do |
|---|---|
| The plan stops on a placeholder or an invalid value | Replace every `<...>` in `terraform.tfvars`; the message names the variable |
| `pai_secondary_cidr` is refused | Choose a /16 to /24 that overlaps no range of EDH's network |
| The plan refuses the desktop documents | Render them again with this cluster's site file (step 2), then apply |
| "Bundle step ... pending" after step 6 | Do that runbook step (steps 4 and 5), then apply again |
| `pai edh doctor` fails a check | Apply the fix it prints |

More fixes: [Setup problems](troubleshooting.md#setup-problems).

## Words you will see

| Word | Meaning |
|---|---|
| Runbook | The list of EDH-side changes that `edh-on-aws/infra` writes into `edh-on-aws/infra/build/` |
| Runbook step | One change in the runbook (its id, for example OP-C6, is a lookup key) |
| EDH-side Terraform folder | `edh-on-aws/operator`: it makes the EDH-side AWS changes once |
| EDH admin sign-in | An 8-hour token for `pai edh admin user` and `pai edh admin stack`, from `pai edh login --role operator`; this page does not need it |
| Foundation | PAI's base layer (`foundation/infra`): buckets, image repositories, roles, and the network it borrows from EDH |
| Guardrail | A deny-only policy that stops EDH's account-wide roles from changing PAI's tagged resources |
| Site file | Your desktop-software settings file, kept outside the repository |
| Catalog entry, preset | One ready-made job, and its size: smoke is a short test, full is a real run |
| Run record | What pai saves about a run: its state, owner, logs and outputs |
| Project | The EDH desktop project (default `pai`), or the PAI `project_name` (default `physical-ai`) |

All terms: [Words used in these docs](reference/architecture.md#words-used-in-these-docs).

## With a team

Doing every step alone is normal. When a team splits the work,
[who usually does which step](reference/setup-steps.md#with-a-team-who-usually-does-which-step) shows the usual
roles.

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](gpu-desktop.md)
- [Pick a tutorial](tutorials/README.md)
- [Add a teammate](onboarding.md#add-a-teammate)
