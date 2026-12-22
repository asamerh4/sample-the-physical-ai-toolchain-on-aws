# Operations

This page covers the tasks that come after the [one-time setup](../one-time-setup.md), each in a safe order. Adding
EDH Catalog jobs and image versions on AWS Batch has run live, and so has each command of a release update. The other
tasks have not run on a live cluster yet; the [validation record](validation.md) has the details.

Several steps name a section of the setup runbook, such as OP-C5. The setup runbook is the file
`<prefix>-<cluster_id>.bundle.md` that
[step 4 of the one-time setup](../one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`. It holds the exact commands for your account, also for the teardown and the EDH upgrade.
The commands on this page run from the root of your clone.

## Add or remove a teammate

An EDH administrator adds and removes engineers from the CLI. First sign in with the operator role. This admin
sign-in is an 8-hour token that never renews.

```bash
pai edh login --user <admin user> --role operator
```

To add an engineer, run the command below. It prints a random initial password once, with the next steps for the new
user.

```bash
pai edh admin user add <user> --email <email>
```

To remove an engineer, run the command below. It asks first, revokes the user's tokens, then deletes the account and
the user's token secret. Neither command has run live yet.

```bash
pai edh admin user remove <user>
```

Before a removal, archive what the team needs from the user's home folder. After it, delete the user's desktops in
the portal under Admin > Virtual Desktops, because their disks cost money. Then remove the user's AWS access.

A cluster may also serve EDH users who do not use the PAI Toolchain. There, the Batch user list names the EDH users
who see the PAI Toolchain's Batch jobs, so update it as well. Edit `edh-on-aws/infra/terraform.tfvars` and set the
list:

```hcl
batch_allowed_users = ["<user>", "<other user>"]
```

Apply `edh-on-aws/infra`, then apply runbook step OP-C5 again. The list matches user names, so a later account with
the same name would inherit the access.

The full steps are in [add a teammate](../onboarding.md#add-a-teammate) and
[remove a teammate](../onboarding.md#remove-a-teammate).

## Tokens, passwords and certificates

Your token renews itself while you use the CLI. After a long pause, or when `pai edh doctor` reports an old scope
(`token.scope`), run `pai edh login` again. The EDH admin sign-in lasts 8 hours and never renews.

The token rules are in [tokens: scope, lifetime and renewal](security.md#tokens-scope-lifetime-and-renewal).
Password resets are in
[renew tokens and reset passwords](../onboarding.md#renew-tokens-and-reset-passwords).

### Move to a new portal certificate

A new portal certificate needs a new pin everywhere. The pin is the SHA-256 fingerprint of EDH's self-signed
certificate. This sequence has not run live as a whole.

1. Read the new pin from AWS Certificate Manager, never from the connection. The certificate is the one on the HTTPS
   listener of EDH's portal load balancer. After an apply, the `cli_settings` output of `edh-on-aws/infra` also holds
   this command, as `tls_pin_command`.

   ```bash
   pai edh admin tls-pin --from-acm <certificate ARN>
   ```

2. Sign in with the new pin on every computer where you use the CLI, your desktops included. A token that is still
   valid stays; the CLI only remembers the new pin.

   ```bash
   pai edh login --tls-pin <sha256>
   ```

3. Edit your site file, `~/pai-site.json`, and set the new pin in its `edh` block:

   ```json
   "tls_pin_sha256": "<sha256>"
   ```

4. Render the install scripts, apply, and install on each desktop. The install rewrites `/etc/pai/config.json` on
   the desktop.

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json
   terraform -chdir=edh-on-aws/infra apply
   pai edh desktop install <desktop>
   ```

5. With team settings, run `pai edh init` again. With a shared `/apps`, run `pai edh env sync` again.

Runbook step OP-C1 gives the portal a trusted certificate and its own DNS name. Then you need no pin. Sign in once
with `--endpoint <portal URL>` for the new name, and clear the pin in your site file. A remembered pin counts only for
the portal name it was remembered for.

## Update to a new release of the PAI Toolchain

Update your clone to the new release, then run the steps below in order. The install re-runs only the stages that
changed. Each command has run live during the setup, but a move from one release to the next has not.

1. Reinstall the CLI from your updated clone:

   ```bash
   pip install -e .
   ```

2. Render the desktop install scripts and apply:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json
   terraform -chdir=edh-on-aws/infra apply
   ```

3. Install on each desktop, then check the deployment. If the doctor reports an old token scope, run
   `pai edh login` again.

   ```bash
   pai edh desktop install <desktop>
   pai edh doctor --aws
   ```

Some updates need more, when they apply to you:

- A changed policy of the PAI Toolchain, which the apply creates under a new name: [swap its revision](#swap-a-policy-revision).
- EKS: apply `edh-on-aws/eks` too.
- Team settings: run `pai edh init --refresh`. A shared `/apps`: run `pai edh env sync`.
- Afterwards, delete the retired versions of the install scripts, as
  [pins, revisions and releases](../../desktop/README.md#pins-revisions-and-releases) describes.

To move only the pai CLI on your desktops, edit your site file and set the new commit in its `pai_cli` block:

```json
"commit": "<git rev-parse HEAD>"
```

Then render, apply and install as in steps 2 and 3.
[Update the pai CLI on desktops](../../desktop/README.md#update-the-pai-cli-on-desktops) has the details.

### Swap a policy revision

The PAI Toolchain never edits a policy that an EDH role carries. A changed policy gets a new revision with a new
name, so the swap attaches the new revision next to the old one and removes the old one last. The guardrail, the
deny-only policy that keeps EDH's roles off the PAI Toolchain's resources ([the guardrail](security.md#the-guardrail)),
stays attached throughout. This swap has not run live.

1. Keep the old revision. Edit `edh-on-aws/infra/terraform.tfvars` and add the old revision's 8-character name
   suffix to `retained_guardrail_revisions`, or to `retained_desktop_read_revisions` for the desktop read policy:

   ```hcl
   retained_guardrail_revisions = ["<old suffix>"]
   ```

   Then apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

2. Attach the new revision. Copy the new inputs from `edh-on-aws/infra/build/` to `edh-on-aws/operator` and apply.
   The apply attaches the new revision next to the old one.

   ```bash
   cp edh-on-aws/infra/build/<prefix>-<cluster_id>.operator.tfvars.json \
     edh-on-aws/operator/bundle.auto.tfvars.json
   terraform -chdir=edh-on-aws/operator apply
   ```

   Then verify the attachments:

   ```bash
   pai edh admin bundle verify --aws
   ```

3. Detach the old revision:

   ```bash
   terraform -chdir=edh-on-aws/operator apply -var detach_superseded=true
   ```

4. Delete the old revision. Remove the old suffix from the list in `terraform.tfvars` and apply `edh-on-aws/infra`
   again, which deletes the old policy. Then copy the new inputs file to `edh-on-aws/operator` once more, so that its
   next apply does not look for the old revision.

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   cp edh-on-aws/infra/build/<prefix>-<cluster_id>.operator.tfvars.json \
     edh-on-aws/operator/bundle.auto.tfvars.json
   ```

## Add an EDH Catalog job or a new image version

A team keeps its own EDH Catalog jobs in a folder of their own, the team overlay. The image lock lists the exact
image versions the jobs run. Both paths have run live on AWS Batch; the EKS part has not.

1. For a team job, check and compile your team overlay. `validate` prints `ok`.

   ```bash
   pai edh catalog validate --overlay team-catalog
   pai edh catalog compile --overlay team-catalog \
     --out team-catalog/catalog.lock.json
   ```

2. For a new image, push it to Amazon ECR, then lock it:

   ```bash
   pai edh admin catalog images <entry ids> \
     --project-name <project name> \
     --build --write-lock
   ```

3. For a team lock, edit `edh-on-aws/infra/terraform.tfvars` and point it at the lock:

   ```hcl
   catalog_lock_path = "/path/to/team-catalog/catalog.lock.json"
   ```

4. Apply:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

5. For EKS, feed the job profiles into `catalog_profiles_json` of `edh-on-aws/eks`, apply it, and refresh the team
   settings:

   ```bash
   terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles > /tmp/profiles.json
   terraform -chdir=edh-on-aws/eks apply -var-file=<cluster>.tfvars \
     -var "catalog_profiles_json=$(cat /tmp/profiles.json)"
   pai edh init --refresh
   ```

Remove a job only while none of its runs is active. The apply deletes the job's role, so a running job can no longer
renew its AWS credentials. The walkthrough is in [bring your own job into the catalog](../catalog-onboarding.md), and
the details are in [deploying a job](../training-jobs.md#deploy-an-entry).

## Roll out a new desktop image

This is only for teams that bake their own desktop image with the PAI Toolchain's software preinstalled. EDH's
default Ubuntu 24.04 stack needs no image. The CLI keeps two versions per stack: N, in use, and N-1, for a rollback.
The stack commands need your EDH admin sign-in. Of these steps only the smoke test has run live, and never on a
desktop from a baked image.

1. Bake the image:

   ```bash
   pai edh image bake --execute --yes
   ```

2. Register it on the candidate stack, a stack for tests:

   ```bash
   pai edh admin stack register --stack pai-isaacsim6-candidate \
     --ami <AMI id> --execute
   ```

3. On a desktop of the candidate stack, run the smoke test, a short self-test of the install:

   ```bash
   pai edh desktop install <desktop> --smoke --accept-eula
   ```

4. Roll the user stack over to the new image. The old image becomes N-1, and existing desktops keep their image.

   ```bash
   pai edh admin stack rollover --stack pai-isaacsim6 \
     --ami <AMI id> --execute
   ```

5. If the new image misbehaves, roll back:

   ```bash
   pai edh admin stack rollover --stack pai-isaacsim6 \
     --rollback --execute
   ```

The details are in [versions, rollover and rollback](../../images/pai-isaacsim6/README.md#versions-rollover-and-rollback).

## Reserved desktops and their reservations

A capacity reservation is capacity that AWS holds for you. The PAI Toolchain owns it; EDH never does. It is billed
around the clock, used or not, until it ends or you cancel it. Nothing in this section has run live.

`capacity_reservations` in `edh-on-aws/infra` creates a reservation, and `existing_capacity_reservation_ids` tags
ones that you made. The plan refuses reservations that EDH created.
`terraform -chdir=edh-on-aws/infra output reserved_desktop_settings` prints the `edh.reserved` block for
`config.json`, as [reserved desktops](configuration.md#reserved-desktops) shows.

`pai edh admin bundle verify --aws` proves by IAM policy simulation that EDH may launch into a reservation but never
cancel, change or re-tag it (runbook step OP-I1.1). Any EDH user can name a reservation by its id, so its seats are
shared.

### Before a reservation ends

The CLI warns a week before the end date. After it, stopped reserved desktops cannot start, and a schedule change does
not help. Before the end date, do one of these three things.

**Extend the reservation.** For a reservation that the PAI Toolchain created, edit
`edh-on-aws/infra/terraform.tfvars` and give it a later `end_date` in `capacity_reservations`, for example:

```hcl
capacity_reservations = {
  desktops = { instance_type = "g6e.4xlarge", availability_zone = "<Availability Zone>",
               instance_count = 2, end_date = "<new end date>" }
}
```

Then apply `edh-on-aws/infra`. For a reservation that you made, extend it directly:

```bash
aws ec2 modify-capacity-reservation \
  --capacity-reservation-id <reservation id> \
  --end-date <new end date>
```

**Let the desktops start without the reservation.** Set each stopped desktop that is pinned to the reservation to
open. This needs EC2 rights, and `pai edh desktop show <desktop>` prints the desktop's `instance_id`.

```bash
aws ec2 modify-instance-capacity-reservation-attributes \
  --instance-id <instance id> \
  --capacity-reservation-specification CapacityReservationPreference=open
```

**Create the desktops again.** Delete the desktops and create them again without `--availability reserved`. Your
home folder stays.

## Budgets and cost tags

The desktop budget is always created, with its monthly limit in `desktop_budget_limit_usd`. It counts the costs whose
EDH tag `edh:JobProject` is your desktop project or `dcv`, plus your reservations. The optional training budget,
`training_budget_limit_usd`, counts the costs tagged `Component` with `isaac-lab` or `gr00t`. Budget alerts have not
run live.

Alerts go to `budget_alert_emails` or `budget_alert_sns_topic_arn`. They fire at 50%, 80% and 100% of the actual cost
and at 100% of the forecast. Without either, the plan warns.

EDH refuses new desktops while the desktop budget is used up, and `pai edh doctor` reports it as `budget.desktop`.
Delete unused desktops, or raise `desktop_budget_limit_usd` and apply `edh-on-aws/infra`.

Budgets count only active cost-allocation tags, which runbook step OP-A2 activates in the payer account. A tag key
can be activated only after it appears on a billed resource, and a new key can take up to a day to show.

## Remove a component from training before you destroy it

A component is a training part of the PAI Toolchain, such as Isaac Lab or GR00T, with its AWS Batch compute. The PAI
Toolchain's EDH queue uses that compute, and AWS Batch cannot delete compute that a queue still uses. So take the
component out of the queue first. This has not run live.

1. Check that none of the component's runs is active:

   ```bash
   pai edh runs list
   ```

2. Edit `edh-on-aws/infra/terraform.tfvars` and list only the components you keep, for example:

   ```hcl
   batch_front_door_components = ["isaac-lab"]
   ```

3. Apply. This removes the component's queue and the job definitions of its EDH Catalog jobs.

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

4. Destroy the component's own Terraform folder, as its README describes.

## Upgrade EDH to a new cluster (blue/green)

EDH upgrades by installing a new cluster next to the old one, then removing the old one. For the PAI Toolchain,
follow this order. It has not run live.

1. Install the new cluster into the same VPC, with EDH's installer.

2. At once, remove the PAI Toolchain's address range from the new cluster's trusted list `<new_cluster_id>-VPC-IP_V4`
   (runbook step OP-U1). The installer adds every range of the VPC to that list, the PAI Toolchain's included.

3. Point your site file at the new cluster. Edit `~/pai-site.json` and set these keys; leave the others as they are:

   ```json
   {
     "cluster_id": "<new cluster id>",
     "document_prefix": "physical-ai-dev-edh-<new cluster id>-desktop-",
     "edh": { "endpoint": "https://<portal host>", "tls_pin_sha256": "<sha256>" }
   }
   ```

   Then render again, because the apply in the next step refuses documents rendered for another cluster:

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site ~/pai-site.json
   ```

4. Point the PAI Toolchain at the new cluster (runbook step OP-U3). Edit `edh-on-aws/infra/terraform.tfvars` and set
   the new id, so that later applies keep it:

   ```hcl
   edh_cluster_id = "<new cluster id>"
   ```

   Then apply. The apply writes a runbook for the new cluster.

   ```bash
   terraform -chdir=edh-on-aws/infra apply -var edh_cluster_id=<new cluster id>
   ```

5. Apply that runbook. Its EDH-side changes put the guardrail on the new cluster's roles. Keep the old cluster's
   attachments until step 9. If a plan in `edh-on-aws/operator` would detach them, use the runbook's AWS CLI commands
   for the new cluster instead.

6. Apply your EKS connections again. During the overlap, `edh_cluster_ids` may list both cluster ids. If you set
   `edh_cluster_ids` in `foundation/infra` for the portal's image list, add the new id there too.

7. Bake optional desktop images again, because an image carries EDH's state from the cluster it was baked on.

8. Every user signs in again with the new cluster's id, portal and pin. With team settings, also run
   `pai edh init --cluster-id <new cluster id> --refresh`.

   ```bash
   pai edh login --user <user> \
     --endpoint <portal URL> \
     --cluster-id <new cluster id> \
     --tls-pin <sha256>
   ```

9. Before you uninstall the old cluster, detach the PAI Toolchain's policies from its roles (runbook step OP-U2).

If the old cluster's installer created the VPC, never run its plain uninstaller while the PAI Toolchain is deployed,
because it deletes resources that the PAI Toolchain depends on. Remove the PAI Toolchain first.

## Remove the PAI Toolchain from an EDH cluster

Remove the PAI Toolchain before EDH. This matters most when EDH's installer created the VPC
(`acknowledge_edh_vpc_lifecycle = true`), because EDH's uninstaller then manages that VPC. The runbook's section
"Teardown (reverse order)" prints the exact commands. This order has not run live.

The destroy of `edh-on-aws/infra` stops at the run-records bucket,
`<project_name>-<environment>-run-records-<account id>`, until you empty it. Emptying it deletes every run record, so
copy the records you want to keep first.

1. Every user deletes their desktops of the PAI Toolchain.

2. Clear the PAI Toolchain's subnets. Set the components' AWS Batch compute to 0 vCPUs, or
   [remove the components](#remove-a-component-from-training-before-you-destroy-it). Remove every other host of the
   PAI Toolchain there, such as Cosmos or Arena hosts.

3. Disconnect each EKS cluster. Apply the EKS cluster's own Terraform folder with `edh_cluster_ids = []`, then
   destroy `edh-on-aws/eks`:

   ```bash
   terraform -chdir=edh-on-aws/eks destroy -var-file=<cluster>.tfvars
   ```

4. Stop the Foundation from publishing the PAI Toolchain's subnets: move it back to its own network, or destroy it.

5. Retire the PAI Toolchain's objects in EDH (runbook step OP-T1). Detach the stacks from its projects and retire its
   stacks. Then deactivate its projects and profiles, restore the Batch user list if you set one, and offboard its
   users.

6. Detach the PAI Toolchain's policies from EDH's roles, the guardrail last (OP-T2).

7. Check that no network interface is left in the PAI Toolchain's subnets, then destroy `edh-on-aws/infra` (OP-T3).
   This also cancels the reservations that it created.

   ```bash
   terraform -chdir=edh-on-aws/infra destroy
   ```

8. Remove the network changes (OP-T4). If you created the S3 endpoint of step OP-N4, remove it with the runbook's AWS
   CLI command. Then remove the client entries and the PAI Toolchain's address range from EDH's network. If you used
   `edh-on-aws/operator`, its destroy removes those two and any attachment left:

   ```bash
   terraform -chdir=edh-on-aws/operator destroy
   ```

9. Remove the VPC Block Public Access exclusions that EDH no longer needs, if you made any (OP-T5).

Two safety locks set this order on purpose. The destroy in step 7 fails while a policy of the PAI Toolchain is still
attached to an EDH role. And AWS refuses to remove the PAI Toolchain's address range while its subnets still exist in
it. More is in the [teardown section of the operator README](../../operator/README.md#remove-the-edh-side-changes).
