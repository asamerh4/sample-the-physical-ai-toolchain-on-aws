# Troubleshooting

Start with `pai edh doctor`. It checks everything that `pai` needs and prints a fix for each failing check. The
sections after it cover one area each. Every problem starts with what you see, followed by its cause and its fix.

Some fixes name a step of the setup runbook, such as OP-N10. The setup runbook is the file
`<prefix>-<cluster_id>.bundle.md` that step 4 of the
[one-time setup](one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`. It lists every setup step with your names, ARNs and ready-to-run commands. The
[runbook reference](reference/setup-steps.md) explains each step.

## Start with `pai edh doctor`

The doctor only reads. Every EDH call is a GET, every AWS call is a Describe, Get, List or Simulate call, and it never
renews your token. Run it on your computer:

```bash
pai edh doctor
```

Add `--aws` for the checks that need your own AWS credentials:

```bash
pai edh doctor --aws
```

Each line names a check and its result, such as `[PASS]` or `[FAIL]`. A failing or warning check adds a line that
starts with `fix:`. The last line sums up:

```text
Summary: <n> pass, <n> warn, <n> fail, <n> skip
```

The doctor exits 0 when no check fails, and 9 when one does. After the one-time setup, every check should pass: 29
with `--aws` in the reference deployment. `--json` prints one document with every check, its status and its fix, and
it holds no secrets. `pai doctor` runs the same checks without `--aws`, as warnings that do not change its own result.

These checks need no sign-in:

- Settings: `cfg.resolve`, `cfg.endpoint`, `cfg.cluster`, `cfg.user`, `cfg.tls`, `cfg.team`, `cfg.availability`
- Network and certificate: `net.reach`, `tls.verify`
- Job catalog: `catalog.lock`, `catalog.compile`, `catalog.drift`, `catalog.contract`

These need your EDH sign-in:

- Token: `token.local`, `token.server`, `token.scope`, `token.breadth`
- EDH and desktops: `edh.version`, `catalog.gpu-stack`, `catalog.stack`, `catalog.profile`, `catalog.gpu-profile`,
  `catalog.project`, `budget.desktop`, `desktops.active`
- AWS Batch: `batch.queues`, `batch.definitions`
- Readiness of the EDH Catalog jobs: `catalog.readiness`
- Amazon EKS: `eks.namespace`, `eks.user-label`, `eks.access`, `eks.clusters`, `eks.version`, `eks.reach`

These run only with `--aws`:

- EDH's own record: `aws.identity`, `edh.ready`, `edh.account-region`, `edh.high-scale`, `edh.endpoint`, `edh.team`
- Guardrail and reservations: `iam.guardrail`, `iam.desktop-reservations`, `iam.guardrail-lambdas`,
  `capacity.targeted`, `capacity.reserved`
- Network access: `network.bpa`
- Desktop software: `software.settings`, `software.documents`, `software.runtime`, `software.sharing`,
  `software.revision`, `software.logs`, `software.skew`
- Your EKS clusters: `eks.cluster:<name>`, `eks.access-entry:<name>`

The exit codes of every command are in [Scripts, agents and exit codes](commands.md#scripts-agents-and-exit-codes).

## Sign-in, certificate and network problems

**`does not match edh.tlsPinSha256` (exit 7).** The portal certificate has changed. Get the current pin with your
AWS credentials, as in [step 2 of the one-time setup](one-time-setup.md#2-get-the-portal-certificate-pin):

```bash
pai edh admin tls-pin --from-acm <certificate ARN>
```

Then sign in again with `--tls-pin <sha256>`.

**`TLS verification of ... failed` (exit 7).** The portal has a self-signed or private-CA certificate. Sign in with
`--tls-pin <sha256>`, or set `edh.caBundle` to your CA's PEM file.

**`connection to ... failed`, a timeout, or a failing `net.reach` (exit 7).** Your network is not on EDH's client
allow-list, or your VPN is off. Connect your VPN, and add your network to the prefix list
`<cluster_id>-Clients-IP_V4`. For machine clients, see runbook step OP-N8.

**Timeouts, and `network.bpa` fails.** VPC Block Public Access is on. Exclude exactly the subnets that the doctor
lists, never the whole VPC or the PAI Toolchain's subnets. Runbook step OP-N10 and
[its reference](reference/setup-steps.md#only-if-vpc-block-public-access-is-on) describe the exclusion.

**`not logged in to EDH`, or HTTP 401 (exit 3).** You have no token, or it expired or was revoked. Run
`pai edh login`. If your token is kept in Secrets Manager, refresh your AWS sign-in first.

**`EDH did not accept the user name or password` (exit 3).** The password is wrong, or your user is outside the
allowed groups. Try the password in the portal, and check that your user is in `pai-users`.

**`the portal did not answer the password exchange` (exit 5).** EDH is not 26.11.x, or the URL is not the portal. Use
the base URL, `https://<portal host>`, or sign in with `--token-stdin`.

**`the portal URL differs from the EDH cluster's own entry` (exit 2).** The URL is not the one that EDH records, so
`pai` sent nothing. Sign in again with the portal host that the message names after `records`.

**`the password prompt needs a terminal` (exit 2).** `pai edh login` ran in a script. Run it in a terminal, or sign
in with `--token-stdin`.

**`Token limit reached` (exit 3).** You hold EDH's maximum of active tokens, five by default. Revoke unused tokens on
the portal page My API Tokens.

**`token.scope` warns, or `catalog.stack` names `GET /api/ldap/user`.** Your token is older than the scope document
of `pai`, and the stack lookup of EDH 26.11.0 needs that path. Run `pai edh login` again: it makes a token with the
current scope.

**`no price estimate for <instance type> ...; continuing without it`.** Neither the AWS Price List API nor EDH's
pricing endpoint answered, and the message gives the reasons in brackets. Nothing blocks you, because the command
goes on. If `token.scope` warns, run `pai edh login` again.

### Adding and removing teammates

These commands have not run live yet.

**`the stored token cannot run operator commands` (exit 3).** You are signed in with your user token. Sign in as an
operator:

```bash
pai edh login --user <admin user> --role operator
```

**`<user> is not an EDH administrator` (exit 3).** The account has no EDH admin rights. Use an EDH admin account.

**`the initial password is shown on this terminal only` (exit 2).** `add` or `reset-password` ran without a terminal,
or with `--json`. Add `--password-file` with a new file outside the repository.

**`could not add <user> to group pai-users`.** The group does not exist yet. Create `pai-users` as in
[step 6 of the one-time setup](one-time-setup.md#6-create-the-user-group-and-the-desktop-project-in-edh) (runbook
step OP-C6), then add the user in the portal under Admin > Groups.

**`EDH did not delete <user>`.** The cluster uses an existing Active Directory or OpenLDAP. Delete the account in the
directory. Its tokens are already revoked.

Signing in, tokens and adding engineers are described in [Onboarding](onboarding.md).

## Desktop and desktop-software problems

### Installing the desktop software

These messages come from `pai edh desktop install`.

**`PAI desktop software is not deployed in this account and Region` (exit 4).** `pai` looked in another Region, or
the install scripts are not deployed. Set `AWS_DEFAULT_REGION` to EDH's Region. If that does not help, apply
`edh-on-aws/infra` with `enable_desktop_software = true`.

**`these AWS credentials belong to an EC2 instance role` (exit 3).** `pai` found a machine role, not your own
identity. Run the install on your computer, with your install identity.

**`no AWS credentials`, `your AWS identity may not ...`, or AccessDenied (exit 3).** Your AWS sign-in expired, or the
identity lacks the install permission. Sign in again and check the install permission (runbook step OP-A1). In the
owner scope, also check that your identity carries your EDH user name as a principal tag (OP-A4).

**`no AWS Region is set` (exit 2).** No setting and no AWS profile names a Region. Set `AWS_DEFAULT_REGION` to EDH's
Region.

**`this desktop is not one of your EDH desktops` (exit 4).** The name is not in your own desktop list. Check the name
with `pai edh desktop list`.

**`<desktop> is stopped` (exit 8).** The desktop is stopped, and `pai` cannot ask you to start it. Add `--start`, or
start the desktop in the portal.

**`EDH is still setting up <desktop>`, then exit 6 after 45 minutes.** EDH's own setup of the desktop has not
finished. Try again later. If it never finishes, create a new desktop.

**`only <n> GiB free on /, this run needs 80 GiB` (exit 5).** The desktop's disk is too small for a first install.
Create a new desktop with a 200 GiB disk, and install there.

**A stage stops on the GPU driver (exit 5).** EDH's driver is missing or older than branch 580. Raise your EDH
cluster's GRID driver setting, then create a new desktop. The PAI Toolchain never installs a driver.

**`<desktop> is busy` (exit 8).** Another install of the desktop software runs on the desktop. Follow it with
`--status --follow`, or stop it with `--cancel`, which has not run live yet.

**`GPU busy` in the smoke test (exit 9).** Isaac Sim or a training run uses the GPU. Close them, then run the smoke
test again.

**`software.runtime` fails.** The shared install library is missing or out of date. Render the install scripts again
and apply `edh-on-aws/infra`. Never edit a script by hand.

```bash
python3 -I edh-on-aws/desktop/render.py --site <site file>
terraform -chdir=edh-on-aws/infra apply
```

`<site file>` is the site file from
[step 3 of the one-time setup](one-time-setup.md#3-enter-your-edh-clusters-connection-details).

### Using the desktop

**Isaac Lab opens no window.** Isaac Lab 3.0 opens none without `--visualizer`. Add `--visualizer newton_gl`.

**The Kit viewer crashes with CUDA error 719.** The Kit viewer, `--visualizer kit`, fails on the GPU of a G7 desktop.
Use `--visualizer newton_gl`.

**A task id that ends in `-v0` is not found on the desktop.** The desktop's Isaac Lab 3.0.0 drops the suffix. Leave
it out, for example `Isaac-Lift-Franka`.

**`you already have 4 linux desktops, EDH's limit` (exit 8).** EDH limits the desktops per user, and stopped desktops
count. Delete a desktop that you no longer need.

**EDH refuses new desktops, and `budget.desktop` fails.** The project's desktop budget is used up. Delete unused
desktops, or raise the project's AWS budget.

**`no capacity to start <desktop>` (exit 5).** AWS has no capacity for the size in the desktop's Availability Zone.
Accept the offered fallback size, or try again later. The fallback has not run live yet.

**`the reservation has ended` (exit 2).** The end date of the capacity reservation has passed. Make a new
reservation, or create the desktop with `--availability workday`. Neither has run live yet.

**`pai edh share grant` asks for your EDH password.** EDH 26.11.0 accepts sharing changes only from a portal sign-in.
Type the password, which `pai` does not keep, or add `--portal`. Sharing has not run live yet.

How to create and use desktops is described in [GPU desktops](gpu-desktop.md).

## Training job problems

`pai edh catalog` shows the readiness of each EDH Catalog job on each backend: whether you can run it here, and if
not, why not. `<entry>` is the id of a job, such as `gpu-check`.

- `ready`: deployed and visible to you. Run it with `pai edh run <entry>`.
- `ready (drift)`: deployed from another catalog version than your checkout's. It runs. To align the two, apply
  `edh-on-aws/infra` again, or update your checkout.
- `ready (legacy)`: deployed without the run recorder, the layer that saves records, logs and outputs. Run
  `pai edh admin catalog images --build <entry> --write-lock`, then apply `edh-on-aws/infra`.
- `not-deployed`: not deployed here, and the reason names what is missing. Follow
  [Deploy an entry](training-jobs.md#deploy-an-entry).
- `not-visible`: its queue is not visible to this EDH cluster. Apply `edh-on-aws/infra` again, because the queue
  needs EDH's visibility tag.
- `disabled`: someone switched the queue off with the kill switch, or on EKS the GPU quota is 0. Apply
  `edh-on-aws/infra` again, which switches the queue on. On EKS, raise `quota` in `edh-on-aws/eks`.
- `not-allowed`: a feature flag or your token's scope blocks the listing. Run `pai edh login` again, then check the
  Batch user list (runbook step OP-C5).
- `unreachable`: EDH could not list the backend. Try again later. `pai edh doctor` checks EDH.

`pai edh run --watch` exits 0 when the run succeeds, 10 when it fails and 130 on Ctrl-C.

**`--watch` exits 10.** The run failed, and `error.kind` in the `--json` output says how, for example `timeout`. Read
`pai edh runs logs <run id>`, or open the job in the EDH portal. For a timeout, raise `--max-runtime`, and add
`--allow-long` to go above the preset's limit.

**`--watch` exits 130.** You pressed Ctrl-C, which cancels nothing. Follow the run again with
`pai edh runs watch <run id>`.

**`still waiting for capacity after 10 minutes`.** The compute environment is at its maximum vCPUs, or the Region has
no capacity for the instance type. Wait: capacity waits are never canceled. In the reference deployment, they took
about 1 to 27 minutes.

**A Batch job is canceled after about 10 minutes in `RUNNABLE`.** AWS Batch cannot place it, because it asks for more
vCPUs or memory than the instances have. Fit the job's resources to the component's instance types, then apply
again.

**`Feature not available` (exit 3).** EDH hides the feature from you, for example because you are not on the Batch
user list, which names who sees the PAI Toolchain's jobs. Add your user to `batch_allowed_users` (runbook step
OP-C5). If someone else runs EDH, ask them.

**Without AWS credentials, `runs show` has no result line, and `runs logs` or `runs artifacts` fails.** The run
record, logs and outputs are in Amazon S3 and Amazon CloudWatch, and `pai` reads them with your own AWS identity.
Sign in to AWS first. `pai edh runs artifacts <run id> --uri` needs no credentials.

**A GR00T fine-tune fails with HTTP 401 from Hugging Face.** The catalog has no Hugging Face token, or the token's
account has not accepted a model license. Map the token in `edh-on-aws/infra/terraform.tfvars`:

```hcl
catalog_secrets = { "hf-token" = "<secret ARN>" }
```

Then apply, and accept the license of `nvidia/Cosmos-Reason2-2B` with that Hugging Face account.

**`Isaac-Lift-Cube-Franka-v0` fails with `FileNotFoundError`.** The catalog image looks for the Franka model at an old
path. Train another task, such as `Isaac-Reach-UR10-v0`, or train Franka on your desktop.

**`pai edh runs show` has no result for `arena-g1-velocity-eval`.** This is a known limitation: the job writes no run
record yet. Read its logs, and its report `results/index.html` in its outputs.

## Amazon EKS problems

**`eks.cluster:<name>` fails.** The cluster runs Kubernetes below 1.36, its public API endpoint is open to every
address, or its private API endpoint is off. Fix it in the cluster's own Terraform, then apply `edh-on-aws/eks`
again. In `cosmos-on-aws/infra`, the settings are `eks_kubernetes_version` and `eks_endpoint_public_access_cidrs`.

**`eks.clusters` warns `your settings name no EKS front door yet`.** Your computer lacks your team's EKS settings
(`edh.eks`), so runs use AWS Batch. Follow [Get the team's EKS settings](run-on-eks.md#get-the-teams-eks-settings).

**`eks.clusters` fails, naming visible clusters that are not your team's.** EDH shows a cluster that the PAI
Toolchain's EKS connection does not cover. Remove that cluster's EDH visibility tag, or connect it with
`edh-on-aws/eks`. Then run `pai edh init --refresh`.

**`the EKS front door refused the job` (exit 5).** An admission policy refused it, and the message names the rule.
Or the namespace quota is used up. Change what the message names: `pai edh eks clusters` lists the job profiles. For
an EDH Catalog job, `pai edh run <entry> --backend eks` sends the right values.

**The EDH portal's EKS job list looks empty.** The portal lists EKS jobs per namespace, and the PAI Toolchain's jobs
run in `edh-jobs`. Open `<portal URL>/containers/eks/list?namespace=edh-jobs`.

**An EKS job waits long before it starts.** EDH's GPU node pool scales up from zero. Wait. In the reference
deployment, the first job waited 13 minutes 36 seconds.

How to run jobs on EKS is described in [Jobs on EKS](run-on-eks.md).

## Setup problems

These come up during the [one-time setup](one-time-setup.md).

**`terraform plan` warns `Bundle step OP-N1 pending`.** The PAI Toolchain's address range is not on EDH's VPC yet.
Apply `edh-on-aws/operator`, then apply `edh-on-aws/infra` again, as in steps
[5](one-time-setup.md#5-connect-edhs-network-and-roles-to-the-pai-toolchain) and
[7](one-time-setup.md#7-create-the-pai-toolchains-subnets) of the one-time setup.

**`terraform plan` warns `Bundle step OP-I1 pending`.** The guardrail is not on EDH's controller role yet, so the PAI
Toolchain holds back its subnets. The fix is the same: apply `edh-on-aws/operator`, then apply `edh-on-aws/infra`
again.

**`iam.guardrail` fails.** The guardrail, the deny-only policy that protects the PAI Toolchain's resources, is
missing. Attach it to EDH's controller role with `edh-on-aws/operator` (runbook step OP-I1).

**`pai edh admin bundle verify --aws` exits 9.** A required runbook step is missing. Do the step that it names.
`pai edh doctor --aws` checks the result too. This check has not run live yet.

**`No rendered PAI desktop documents` in a plan.** The install scripts are not rendered yet. Render them, then plan
again:

```bash
python3 -I edh-on-aws/desktop/render.py --site <site file>
```

**`catalog.stack` fails because neither stack is visible.** EDH's default Ubuntu 24.04 stack is not on the desktop
project `pai`. Attach it in the EDH portal, as in step 6 of the one-time setup (runbook step OP-C4.1), or set
`edh.softwareStackId`.

**`budget.desktop` warns that the project has no AWS budget.** The desktop budget is not linked to the project. Link
it in the EDH portal (runbook step OP-C4.1).

**A Foundation plan destroys the Foundation's own VPC.** A deployed Foundation was switched from `create` to
`existing`. Do not apply. Choose `network_mode` before the Foundation's first apply, as the
[one-time setup](one-time-setup.md) explains.

**An EDH Catalog job is `not-deployed`.** Its image is not locked, its component is missing, or an adoption value is
missing. `pai edh catalog` and `terraform -chdir=edh-on-aws/infra output catalog_front_door` say which.

## Still stuck

Save the doctor's report as JSON. This form of the command has not run live yet.

```bash
pai edh doctor --aws --json > doctor.json
```

The report holds no secrets, but it can name your cluster, portal and AWS account. Remove those values before you
post it in a public issue. If someone else runs your EDH cluster, send them the report.
