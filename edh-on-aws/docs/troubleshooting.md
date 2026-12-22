# Fix a problem

Status (2026-12-21): [partly tested live](../README.md#validation-status). `pai edh doctor` is tested live. A fix
that uses a feature with no live run says "not tested live".

## What you get

One page with each symptom, its cause and the fix that you can apply yourself. Start with `pai edh doctor`: in the
newcomer test, it took 3 seconds.

## Start with `pai edh doctor`

`pai edh doctor` is a read-only check of everything that pai needs. Run it on your computer:

```bash
pai edh doctor         # tested live
pai edh doctor --aws   # tested live
```

Each line names a check and its result, such as `[PASS]` or `[FAIL]`. A failing or warning check adds a line that
starts with `fix:`. The last line reads `Summary: <n> pass, <n> warn, <n> fail, <n> skip`.

The doctor exits 0 when no check fails, and 9 when one does. `--aws` adds the checks that need your own AWS
credentials; in the live test, it passed 29 checks.

- It only reads. Every EDH call is a GET, and every AWS call is a Describe, Get, List or Simulate call. It never
  renews your token.
- `--json` prints one document with every check, its status and its fix. It holds no secrets.
- `pai doctor` runs the same checks without `--aws`, as warnings that do not change its own result.

The checks, by area:

| Area | Check keys | Needs |
|---|---|---|
| Settings | `cfg.resolve`, `cfg.endpoint`, `cfg.cluster`, `cfg.user`, `cfg.tls`, `cfg.team`, `cfg.availability` | Nothing |
| Network and certificate | `net.reach`, `tls.verify` | Nothing |
| Token | `token.local`, `token.server`, `token.scope`, `token.breadth` | Your sign-in |
| EDH and desktops | `edh.version`, `catalog.gpu-stack`, `catalog.stack`, `catalog.profile`, `catalog.gpu-profile`, `catalog.project`, `budget.desktop`, `desktops.active` | Your sign-in |
| AWS Batch | `batch.queues`, `batch.definitions` | Your sign-in |
| Job catalog | `catalog.lock`, `catalog.compile`, `catalog.readiness`, `catalog.drift`, `catalog.contract` | The catalog, and your sign-in for readiness |
| Amazon EKS | `eks.namespace`, `eks.user-label`, `eks.access`, `eks.clusters`, `eks.version`, `eks.reach` | Your sign-in |
| EDH's own record | `aws.identity`, `edh.ready`, `edh.account-region`, `edh.high-scale`, `edh.endpoint`, `edh.team` | `--aws` |
| Guardrail and reservations | `iam.guardrail`, `iam.desktop-reservations`, `iam.guardrail-lambdas`, `capacity.targeted`, `capacity.reserved` | `--aws` |
| Network access | `network.bpa` | `--aws` |
| Desktop software | `software.settings`, `software.documents`, `software.runtime`, `software.sharing`, `software.revision`, `software.logs`, `software.skew` | `--aws` |
| Your EKS clusters | `eks.cluster:<name>`, `eks.access-entry:<name>` | `--aws` |

The exit codes of every command are in [Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).

## Sign-in, certificate and network problems

A fix that names a runbook step, such as OP-N10, points to one step of the setup runbook
([Every step](reference/setup-steps.md#every-step)).

| Symptom | Cause | Fix |
|---|---|---|
| `does not match edh.tlsPinSha256` (exit 7) | The portal certificate changed | Get the current pin with your AWS credentials: `pai edh admin tls-pin --from-acm <certificate ARN>`. Sign in again with `--tls-pin <sha256>` |
| `TLS verification of ... failed` (exit 7) | A self-signed or private-CA portal certificate | Sign in with `--tls-pin <sha256>`, or set `edh.caBundle` to your CA's PEM file |
| `connection to ... failed`, a timeout, or `net.reach` fails (exit 7) | Your network is not on EDH's client allow-list, or your VPN is off | Connect your VPN. Add your network to the prefix list `<cluster_id>-Clients-IP_V4` (runbook step OP-N8 for machine clients) |
| Timeouts, and `network.bpa` fails | VPC Block Public Access is on | Exclude exactly the subnets that the doctor lists (runbook step OP-N10), never the whole VPC or the PAI subnets |
| `not logged in to EDH`, or HTTP 401 (exit 3) | No token, or it expired or was revoked | Run `pai edh login`. With a token in Secrets Manager, refresh your AWS sign-in first |
| `EDH did not accept the user name or password` (exit 3) | A wrong password, or a user outside the allowed groups | Try the password in the portal. Check that your user is in `pai-users` |
| `the portal did not answer the password exchange` (exit 5) | EDH is not 26.11.x, or the URL is not the portal | Use the base URL, `https://<host>`, or sign in with `--token-stdin` |
| `the portal URL differs from the EDH cluster's own entry` (exit 2) | The URL is not the one EDH records, so pai sent nothing | Sign in again with the portal host that the message names after `records` |
| `the password prompt needs a terminal` (exit 2) | `pai edh login` ran in a script | Run it in a terminal, or sign in with `--token-stdin` |
| `Token limit reached` (exit 3) | You hold EDH's maximum of active tokens, five by default | Revoke unused tokens on the My API Tokens page |
| `token.scope` warns, or `catalog.stack` names `GET /api/ldap/user` | Your token is older than pai's scope document; EDH 26.11.0's stack lookup needs that path | Run `pai edh login` again. It makes a token with the current scope |
| `no price estimate for <instance type> ...; continuing without it` | Neither the AWS Price List API nor EDH's pricing endpoint answered; the reasons are in brackets | Nothing blocks you: the command goes on. If `token.scope` warns, run `pai edh login` again |

Adding and removing teammates (not tested live):

| Symptom | Cause | Fix |
|---|---|---|
| `the stored token cannot run operator commands` (exit 3) | You are signed in with your user token | Sign in with `pai edh login --user <admin> --role operator` |
| `<user> is not an EDH administrator` (exit 3) | The account has no EDH admin rights | Use an EDH admin account |
| `the initial password is shown on this terminal only` (exit 2) | `add` or `reset-password` ran without a terminal, or with `--json` | Add `--password-file` with a new file outside the repository |
| `could not add <user> to group pai-users` | The group does not exist yet | Create the PAI groups (runbook step OP-C6), then add the user in the portal (Admin > Groups) |
| `EDH did not delete <user>` | The cluster uses an existing Active Directory or OpenLDAP | Delete the account in the directory. Its tokens are already revoked |

The sign-in steps are in [Sign in, and add or remove teammates](onboarding.md).

## Desktop and desktop-software problems

Installing the PAI software with `pai edh desktop install`:

| Symptom | Cause | Fix |
|---|---|---|
| `PAI desktop software is not deployed in this account and Region` (exit 4) | pai looked in another Region, or the scripts are not deployed | Set `AWS_DEFAULT_REGION` to EDH's Region. Else apply `edh-on-aws/infra` with `enable_desktop_software = true` |
| `these AWS credentials belong to an EC2 instance role` (exit 3) | pai found a machine role, not your own identity | Run the install on your computer, with your install identity |
| `no AWS credentials`, `your AWS identity may not ...`, or AccessDenied (exit 3) | Your AWS sign-in expired, or the identity lacks the install permission | Sign in again. Check the install permission (runbook step OP-A1), and with owner scope its attribute (OP-A4) |
| `no AWS Region is set` (exit 2) | No setting and no AWS profile names a Region | Set `AWS_DEFAULT_REGION` to EDH's Region |
| `this desktop is not one of your EDH desktops` (exit 4) | The name is not in your own desktop list | Check the name with `pai edh desktop list` |
| `<desktop> is stopped` (exit 8) | The desktop is stopped, and pai cannot ask you to start it | Add `--start`, or start the desktop in the portal |
| `EDH is still setting up <desktop>`, then exit 6 after 45 minutes | EDH's own setup of the desktop has not finished | Try again later. If it never finishes, create a new desktop |
| `only <n> GiB free on /, this run needs 80 GiB` (exit 5) | The desktop's disk is too small for a first install | Create a new desktop with a 200 GiB disk, then install there |
| A stage stops on the GPU driver (exit 5) | EDH's driver is missing or older than branch 580 | Raise your EDH cluster's GRID driver setting, then create a new desktop. PAI never installs a driver |
| `<desktop> is busy` (exit 8) | Another PAI install runs on the desktop | Follow it with `--status --follow`, or stop it with `--cancel` (not tested live) |
| `GPU busy` in the smoke test (exit 9) | Isaac Sim or a training run uses the GPU | Close them, then run the smoke test again |
| `software.runtime` fails | The shared install library is missing or out of date | Render the scripts again and apply `edh-on-aws/infra`. Never edit a script by hand |

Using the desktop:

| Symptom | Cause | Fix |
|---|---|---|
| Isaac Lab opens no window | Isaac Lab 3.0 opens none without `--visualizer` | Add `--visualizer newton_gl` |
| The Kit viewer crashes with CUDA error 719 | The Kit viewer, `--visualizer kit`, failed live on the GPU of a G7 desktop | Use `--visualizer newton_gl` |
| A task id that ends in `-v0` is not found on the desktop | The desktop's Isaac Lab 3.0.0 drops the suffix | Leave out the suffix, for example `Isaac-Lift-Franka` |
| `you already have 4 linux desktops, EDH's limit` (exit 8) | EDH's limit per user, with stopped desktops included | Delete a desktop that you no longer need |
| EDH refuses new desktops, and `budget.desktop` fails | The project's desktop budget is used up | Delete unused desktops, or raise the project's AWS budget |
| `no capacity to start <desktop>` (exit 5) | No capacity for the size in the desktop's Availability Zone | Accept the offered fallback size, or try again later (not tested live) |
| `the reservation has ended` (exit 2) | The capacity reservation's end date has passed | Make a new reservation, or create the desktop with `--availability workday` (not tested live) |
| `pai edh share grant` asks for your EDH password | EDH 26.11.0 accepts sharing changes only from a portal sign-in | Type the password, which pai does not keep, or add `--portal` (not tested live) |

The desktop steps are in [Get a GPU desktop with Isaac Sim and Isaac Lab](gpu-desktop.md).

## Training job problems

`pai edh catalog` shows each entry's readiness on each backend: whether you can run it here, and if not, why not.

| State | Meaning | Fix |
|---|---|---|
| `ready` | Deployed and visible to you | Run it: `pai edh run <entry>` |
| `ready (drift)` | Deployed from another catalog version than your checkout's | It runs. Apply `edh-on-aws/infra` again, or update your checkout |
| `ready (legacy)` | Deployed without the run recorder, the layer that saves records, logs and outputs | Run `pai edh admin catalog images --build <entry> --write-lock`, then apply `edh-on-aws/infra` |
| `not-deployed` | Not deployed here; the reason names what is missing | Follow [Deploy an entry](training-jobs.md#deploy-an-entry) |
| `not-visible` | Its queue is not visible to this EDH cluster | Apply `edh-on-aws/infra` again: the queue needs EDH's visibility tag |
| `disabled` | Someone switched the queue off (the kill switch); on EKS, the GPU quota is 0 | Apply `edh-on-aws/infra` again, which switches the queue on. On EKS, raise `quota` in `edh-on-aws/eks` |
| `not-allowed` | A feature flag or your token's scope blocks the listing | Run `pai edh login` again. Then check the Batch user list (runbook step OP-C5) |
| `unreachable` | EDH could not list the backend | Try again later. `pai edh doctor` checks EDH |

Other problems with jobs. `pai edh run --watch` exits 0 when the run succeeds, 10 when it fails and 130 on Ctrl-C:

| Symptom | Cause | Fix |
|---|---|---|
| `--watch` exits 10 | The run failed; `error.kind` in `--json` says how, for example `timeout` | Read `pai edh runs logs <run id>`, or open the job in the EDH portal. For a timeout, raise `--max-runtime`, with `--allow-long` above the preset's |
| `--watch` exits 130 | You pressed Ctrl-C, which cancels nothing | Follow the run again: `pai edh runs watch <run id>` |
| `still waiting for capacity after 10 minutes` | The compute environment is at its maximum vCPUs, or the Region has no capacity for the instance type | Wait: capacity waits are never canceled. In the live test, they took about 1 to 27 minutes |
| A Batch job is canceled after about 10 minutes in `RUNNABLE` | AWS Batch cannot place it: it asks for more vCPUs or memory than the instances have | Fit the entry's resources to the component's instance types, then apply again |
| `Feature not available` (exit 3) | EDH hides it from you, for example because the Batch user list, which names who sees PAI's jobs, lacks you | Add your user to `batch_allowed_users` (runbook step OP-C5). If someone else runs EDH, ask them |
| Without AWS credentials, `runs show` has no result line, and `runs logs` or `runs artifacts` fails | The run record, logs and outputs are in Amazon S3 and Amazon CloudWatch, read with your own AWS identity | Sign in to AWS first. `pai edh runs artifacts <run id> --uri` needs no credentials |
| A GR00T fine-tune fails with HTTP 401 from Hugging Face | No Hugging Face token in the catalog, or a model license that the account has not accepted | Map the token in `edh-on-aws/infra`: `catalog_secrets = { "hf-token" = "<secret ARN>" }`. Accept the license of `nvidia/Cosmos-Reason2-2B` with that account |
| `Isaac-Lift-Cube-Franka-v0` fails with `FileNotFoundError` | The catalog image looks for the Franka model at an old path | Train another task, such as `Isaac-Reach-UR10-v0`, or train Franka on your desktop |
| `pai edh runs show` has no result for `arena-g1-velocity-eval` | A known limitation: this entry writes no run record yet | Read its logs, and its report `results/index.html` in its outputs |

## Amazon EKS problems

| Symptom | Cause | Fix |
|---|---|---|
| `eks.cluster:<name>` fails | Kubernetes below 1.36, a public API endpoint open to every address, or the private API endpoint off | Fix it in the cluster's own Terraform (in `cosmos-on-aws/infra`: `eks_kubernetes_version`, `eks_endpoint_public_access_cidrs`), then apply `edh-on-aws/eks` again |
| `eks.clusters` warns `your settings name no EKS front door yet` | Your computer lacks your team's EKS settings (`edh.eks`), so runs use AWS Batch | Follow [Get the team's EKS settings](run-on-eks.md#get-the-teams-eks-settings) |
| `eks.clusters` fails, naming visible clusters that are not your team's | EDH shows a cluster that PAI's EKS connection does not cover | Remove that cluster's EDH visibility tag, or connect it with `edh-on-aws/eks`. Then run `pai edh init --refresh` |
| `the EKS front door refused the job` (exit 5) | An admission policy refused it and the message names the rule, or the namespace quota is used up | Change what the message names: `pai edh eks clusters` lists the job profiles. For a catalog entry, `pai edh run <entry> --backend eks` sends the right values |
| The EDH portal's EKS job list looks empty | The portal lists EKS jobs per namespace, and PAI's jobs run in `edh-jobs` | Open `<portal URL>/containers/eks/list?namespace=edh-jobs` |
| An EKS job waits long before it starts | EDH's GPU node pool scales up from zero | Wait. In the live test, the first job waited 13 minutes 36 seconds |

The EKS steps are in [Run jobs on your Amazon EKS cluster](run-on-eks.md).

## Setup problems

These come up during the one-time setup, when you connect PAI to your EDH cluster. `edh-on-aws/infra` writes the
setup runbook into `edh-on-aws/infra/build/`.

| Symptom | Cause | Fix |
|---|---|---|
| `terraform plan` warns `Bundle step OP-N1 pending` | PAI's address range is not on EDH's VPC yet | Apply `edh-on-aws/operator`, then apply `edh-on-aws/infra` again |
| `terraform plan` warns `Bundle step OP-I1 pending` | The guardrail is not on EDH's controller role, so PAI holds its subnets back | Apply `edh-on-aws/operator`, then apply `edh-on-aws/infra` again |
| `iam.guardrail` fails | The guardrail, the deny-only policy that protects PAI's resources, is missing | Attach it to EDH's controller role with `edh-on-aws/operator` (runbook step OP-I1) |
| `pai edh admin bundle verify --aws` exits 9 (not tested live) | A required runbook step is missing | Do the step that it names. `pai edh doctor --aws` checks the result too |
| `No rendered PAI desktop documents` in a plan | The install scripts are not rendered yet | Run `python3 -I edh-on-aws/desktop/render.py --site <site file>`, then plan again |
| `catalog.stack` fails: neither stack is visible | EDH's default Ubuntu 24.04 stack is not on the PAI desktop project | Attach it in the EDH portal (runbook step OP-C4.1), or set `edh.softwareStackId` |
| `budget.desktop` warns that the project has no AWS budget | The desktop budget is not linked to the project | Link it in the EDH portal (runbook step OP-C4.1) |
| A Foundation plan destroys the Foundation's own VPC | A deployed Foundation (PAI's base layer) switched from `create` to `existing` | Do not apply. Choose `network_mode` before the Foundation's first apply ([one-time setup](one-time-setup.md)) |
| A catalog entry is `not-deployed` | Its image is not locked, its component is missing, or an adoption value is missing | `pai edh catalog` and `terraform -chdir=edh-on-aws/infra output catalog_front_door` say which |

For VPC Block Public Access, see
[Only if VPC Block Public Access is on](reference/setup-steps.md#only-if-vpc-block-public-access-is-on).

## Still stuck

Save the doctor's report:

```bash
pai edh doctor --aws --json > doctor.json   # not tested live
```

It holds no secrets, but it can name your cluster, portal and AWS account. Remove those values before you post it in
a public issue. If someone else runs your EDH cluster, send them the report.

## Next

- [Sign in, and add or remove teammates](onboarding.md)
- [Get a GPU desktop with Isaac Sim and Isaac Lab](gpu-desktop.md)
- [Train and evaluate on AWS with your EDH sign-in](training-jobs.md)
