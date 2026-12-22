# Keep it running: updates, users and removal (reference)

Status (2026-12-21): [partly tested live](../../README.md#validation-status). A new catalog entry or image version is
tested live on AWS Batch, and the commands of a release update ran during the setup. The other tasks have not run on
a live cluster yet.

## What you get

The tasks that come after the setup, each in a safe order. Each section starts with its own status.

| When this happens | Go to | Status |
|---|---|---|
| Someone joins or leaves the team | [A teammate joins or leaves](#a-teammate-joins-or-leaves) | Not tested live |
| A token runs out, or the portal certificate changes | [Tokens, passwords and certificates](#tokens-passwords-and-certificates) | Not tested live |
| You update PAI to a new release | [A new PAI release](#a-new-pai-release) | Partly tested live |
| You add a job or a new image to the catalog | [A new catalog entry or image version](#a-new-catalog-entry-or-image-version) | Tested live on AWS Batch |
| You publish a new desktop image | [Desktop images and stacks](#desktop-images-and-stacks-roll-over-and-roll-back) | Not tested live |
| A reservation for reserved desktops ends | [Reserved desktops](#reserved-desktops-and-their-reservations) | Not tested live |
| A budget alert arrives | [Budgets and cost tags](#budgets-and-cost-tags) | Not tested live |
| You stop using a training component | [Remove a component](#remove-a-component-from-training-before-you-destroy-it) | Not tested live |
| EDH has a new release | [Upgrade EDH](#upgrade-edh-to-a-new-cluster-bluegreen) | Not tested live |
| You stop using PAI on this cluster | [Remove PAI](#remove-pai-from-an-edh-cluster) | Not tested live |

The runbook is the set of setup files that `edh-on-aws/infra` writes into `edh-on-aws/infra/build/`. It prints the
exact commands for your account, also for the teardown and the EDH upgrade.

## A teammate joins or leaves

Status: not tested live.

```bash
pai edh login --user <admin> --role operator     # not tested live
pai edh admin user add <user> --email <email>    # not tested live
pai edh admin user remove <user>                 # not tested live
```

The first line is your EDH admin sign-in, an 8-hour token. `add` prints a random initial password once, with the
next steps for the new user. `remove` asks first, revokes the user's tokens, then deletes the account and the user's
token secret.

- Before a removal, archive what the team needs from the user's home folder.
- After it, delete the user's desktops in the portal (Admin > Virtual Desktops), because their disks cost money.
  Then remove the user's AWS access.
- On a cluster shared with non-PAI users, also update the Batch user list, which names the EDH users who see PAI's
  Batch jobs. Change `batch_allowed_users`, apply `edh-on-aws/infra`, then apply runbook step OP-C5 again. The list
  matches user names, so a later account with the same name would inherit the access.

The full steps: [add a teammate](../onboarding.md#add-a-teammate) and
[remove a teammate](../onboarding.md#remove-a-teammate).

## Tokens, passwords and certificates

Status: not tested live as a whole. The commands marked tested live ran during the setup.

- Your token renews itself while you use pai. After a long pause, or when `pai edh doctor` reports an old scope
  (`token.scope`), run `pai edh login` again. The EDH admin sign-in lasts 8 hours and never renews.
- Token rules: [tokens: scope, lifetime and renewal](security.md#tokens-scope-lifetime-and-renewal). Password
  resets: [renew tokens and reset passwords](../onboarding.md#renew-tokens-and-reset-passwords-not-tested-live).

A new portal certificate needs a new pin everywhere. The pin is the fingerprint of EDH's self-signed certificate.

1. Read the new pin from AWS Certificate Manager, never from the connection. The certificate is the one on the
   HTTPS listener of EDH's portal load balancer. After an apply, the `cli_settings` output of `edh-on-aws/infra`
   also holds this command, as `tls_pin_command`.

   ```bash
   pai edh admin tls-pin --from-acm arn:aws:acm:<region>:111122223333:certificate/<id>   # not tested live
   ```

2. Sign in with the new pin on every computer where you use pai, your desktops included. A token that is still
   valid stays; pai only remembers the new pin.

   ```bash
   pai edh login --tls-pin <sha256>   # not tested live
   ```

3. Put the pin into your site file (`edh.tls_pin_sha256`). Then render, apply and install: the install rewrites
   `/etc/pai/config.json` on the desktop.

   ```bash
   python3 -I edh-on-aws/desktop/render.py --site <site file>   # tested live
   terraform -chdir=edh-on-aws/infra apply                     # tested live
   pai edh desktop install <desktop>                           # tested live
   ```

4. With team settings, run `pai edh init` again. With shared `/apps`, run `pai edh env sync` again.

Runbook step OP-C1 gives the portal a trusted certificate and its own DNS name. Then you need no pin: sign in once
with `--endpoint <portal URL>` for the new name, and clear the pin in your site file. A remembered pin counts only
for the portal name it was remembered for.

## A new PAI release

Status: partly tested live. Each command ran live during the setup; a move from one release to the next has not.

```bash
pip install -e .                                                     # tested live
python3 -I edh-on-aws/desktop/render.py --site <site file>           # tested live
terraform -chdir=edh-on-aws/infra apply                              # tested live
pai edh desktop install <desktop>                                    # tested live
pai edh doctor --aws                                                 # tested live
```

Update your clone to the new release, then run these commands in order. The install re-runs only the stages that
changed. If the doctor reports an old token scope, run `pai edh login` again. Also, when they apply to you:

- a changed PAI policy, which the apply creates under a new name: [swap its revision](#swap-a-policy-revision);
- EKS: apply `edh-on-aws/eks` too;
- team settings: `pai edh init --refresh`; shared `/apps`: `pai edh env sync`;
- afterwards: delete the retired versions of the install scripts
  ([pins, revisions and releases](../../desktop/README.md#pins-revisions-and-releases)).

To move only the pai CLI on your desktops, change `pai_cli.commit` in your site file. Then render, apply and install
([update the pai CLI on desktops](../../desktop/README.md#update-the-pai-cli-on-desktops)).

### Swap a policy revision

Status: not tested live.

PAI never edits a policy that an EDH role carries; a changed policy gets a new revision with a new name. The
guardrail, the deny-only policy that keeps EDH's roles off PAI's resources ([the guardrail](security.md#the-guardrail)),
stays attached throughout:

1. Keep the old revision: add its 8-character name suffix to `retained_guardrail_revisions` or
   `retained_desktop_read_revisions` in `edh-on-aws/infra`, and apply.
2. In `edh-on-aws/operator`, copy the new inputs from `edh-on-aws/infra/build/`, apply, and verify. The apply
   attaches the new revision next to the old one.
3. Detach the old revision there.
4. Remove the old suffix from the list, and apply `edh-on-aws/infra` again. This deletes the old policy. Copy the
   new inputs file to `edh-on-aws/operator` once more, so its next apply does not look for the old revision.

```bash
# in edh-on-aws/operator, not tested live
cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
terraform apply
pai edh admin bundle verify --aws
terraform apply -var detach_superseded=true
```

## A new catalog entry or image version

Status: tested live on 2026-12-21 on AWS Batch, with a team entry and with new images. The EKS part is not tested
live.

```bash
pai edh catalog validate --overlay team-catalog                                             # tested live
pai edh catalog compile --overlay team-catalog --out team-catalog/catalog.lock.json         # tested live
pai edh admin catalog images <entry_ids> --project-name <project_name> --build --write-lock   # tested live
terraform -chdir=edh-on-aws/infra apply                                                      # tested live
```

1. For a team entry: check and compile your team overlay, the folder with your own entries. `validate` prints `ok`.
2. For a new image: push it to Amazon ECR, then lock it. The image lock lists the exact image versions your jobs run.
3. Apply `edh-on-aws/infra`, with `catalog_lock_path` set for a team lock. In the live test, a new entry added 4
   resources and changed 2.
4. For EKS (not tested live): feed `terraform -chdir=edh-on-aws/infra output -raw catalog_eks_profiles` into
   `catalog_profiles_json` of `edh-on-aws/eks`, apply it, and run `pai edh init --refresh`.

Remove an entry only while none of its runs is active. The apply deletes the entry's job role, so a running job can
no longer renew its AWS credentials. The walk-through is in [bring your own job into the catalog](../catalog-onboarding.md),
the details in [deploy an entry](../training-jobs.md#deploy-an-entry).

## Desktop images and stacks: roll over and roll back

Status: not tested live. The smoke test passed live on EDH's default stack, but never on a desktop from a baked
image.

This is only for teams that bake their own desktop image with the PAI software preinstalled. EDH's default Ubuntu
24.04 stack needs no image. pai keeps two versions per stack: N, in use, and N-1, for a rollback.

```bash
pai edh image bake --execute --yes                                                       # not tested live
pai edh admin stack register --stack pai-isaacsim6-candidate --ami <ami-id> --execute     # not tested live
pai edh desktop install <desktop> --smoke --accept-eula                                  # tested live
pai edh admin stack rollover --stack pai-isaacsim6 --ami <ami-id> --execute              # not tested live
pai edh admin stack rollover --stack pai-isaacsim6 --rollback --execute                  # not tested live
```

1. Bake the image, then register it on the candidate stack, a stack for tests.
2. On a desktop of the candidate stack, run the smoke test, a short self-test of the install.
3. Roll the user stack over to the new image. The old image becomes N-1.
4. If the new image misbehaves, roll back.

Existing desktops keep their image. The stack commands need your EDH admin sign-in. Details:
[versions, rollover and rollback](../../images/pai-isaacsim6/README.md#versions-rollover-and-rollback).

## Reserved desktops and their reservations

Status: not tested live.

A capacity reservation is capacity that AWS holds for you. PAI owns it; EDH never does. It is billed around the
clock, used or not, until it ends or you cancel it.

- `capacity_reservations` in `edh-on-aws/infra` creates one, and `existing_capacity_reservation_ids` tags ones that
  you made. The plan refuses reservations that EDH created.
- `terraform -chdir=edh-on-aws/infra output reserved_desktop_settings` prints the `edh.reserved` block
  ([reserved desktops](configuration.md#reserved-desktops)).
- `pai edh admin bundle verify --aws` proves by IAM policy simulation that EDH may launch into a reservation but
  never cancel, change or re-tag it (runbook step OP-I1.1).
- Any EDH user can name a reservation by its id, so its seats are shared.

pai warns a week before the end date. After it, stopped reserved desktops cannot start, and a schedule change does
not help. Before the end date, do one of these:

1. Extend the reservation: change its `end_date` in `capacity_reservations` and apply, or run the first command
   below for one that you made.
2. Set each stopped desktop that is pinned to the reservation to open, with the second command. It needs EC2
   rights. `pai edh desktop show <desktop>` prints the desktop's `instance_id`.
3. Delete the desktops and create them again without `--availability reserved`. Your home folder stays.

```bash
aws ec2 modify-capacity-reservation --capacity-reservation-id <id> --end-date <date>   # not tested live
aws ec2 modify-instance-capacity-reservation-attributes --instance-id <id> --capacity-reservation-specification CapacityReservationPreference=open   # not tested live
```

## Budgets and cost tags

Status: not tested live.

| Budget | Set it with | What it counts |
|---|---|---|
| Desktop budget (always created) | `desktop_budget_limit_usd` | Costs tagged with EDH's `edh:JobProject` for your desktop project and `dcv`, plus your reservations |
| Training budget (optional) | `training_budget_limit_usd` | Costs tagged `Component`: `isaac-lab` and `gr00t` |

- Alerts go to `budget_alert_emails` or `budget_alert_sns_topic_arn`. They fire at 50%, 80% and 100% of the actual
  cost and at 100% of the forecast. Without either, the plan warns.
- EDH refuses new desktops while the desktop budget is used up (`budget.desktop` in `pai edh doctor`). Delete
  unused desktops, or raise `desktop_budget_limit_usd` and apply `edh-on-aws/infra`.
- Budgets count only active cost-allocation tags (runbook step OP-A2, in the payer account). A tag key can be
  activated only after it appears on a billed resource, and a new key can take up to a day to show.

## Remove a component from training before you destroy it

Status: not tested live.

A component is a training part of PAI, such as Isaac Lab or GR00T, with its AWS Batch compute. PAI's EDH queue uses
that compute, and AWS Batch cannot delete compute that a queue still uses. So:

1. Check that none of the component's runs is active: `pai edh runs list`.
2. Set `batch_front_door_components` to the components you keep, for example `["isaac-lab"]`, and apply
   `edh-on-aws/infra`. This removes the component's queue and the job definitions of its catalog entries.
3. Destroy the component's own Terraform folder, as its README describes.

## Upgrade EDH to a new cluster (blue/green)

Status: not tested live.

EDH upgrades by installing a new cluster next to the old one, then removing the old one. For PAI, follow this order:

1. Install the new cluster into the same VPC, with EDH's installer.
2. At once, remove PAI's address range from its trusted list `<new-id>-VPC-IP_V4` (runbook step OP-U1). The installer
   adds every range of the VPC to that list, PAI's included.
3. In your site file, set `cluster_id`, `document_prefix`, the portal URL and the pin for the new cluster. Then
   render again: the apply in the next step refuses documents rendered for another cluster.
4. Point PAI at the new cluster (OP-U3). Set the new id as `edh_cluster_id` in `terraform.tfvars`, so later applies
   keep it, and apply `edh-on-aws/infra` (first command below). The apply writes a runbook for the new cluster.
5. Apply that runbook. Its EDH-side changes put the guardrail on the new cluster's roles. Keep the old cluster's
   attachments until step 9: if a plan in `edh-on-aws/operator` would detach them, use the runbook's AWS CLI
   commands for the new cluster instead.
6. Apply your EKS connections again. During the overlap, `edh_cluster_ids` may list both cluster ids. If you set
   `edh_cluster_ids` in `foundation/infra` for the portal's image list, add the new id there too.
7. Bake optional desktop images again: an image carries EDH's state from the cluster it was baked on.
8. Every user signs in again with the new cluster's id, portal and pin (second command below). With team settings,
   also run `pai edh init --cluster-id <new cluster id> --refresh`.
9. Before you uninstall the old cluster, detach the PAI policies from its roles (OP-U2).

```bash
terraform -chdir=edh-on-aws/infra apply -var edh_cluster_id=<new cluster id>                         # not tested live
pai edh login --user <you> --endpoint <portal URL> --cluster-id <new cluster id> --tls-pin <sha256>   # not tested live
```

> **Warning:** When the old cluster's installer created the VPC, never run its plain uninstaller while PAI is
> deployed. It deletes resources that PAI depends on. Remove PAI first.

## Remove PAI from an EDH cluster

Status: not tested live.

Remove PAI before EDH. This matters most when EDH's installer created the VPC (`acknowledge_edh_vpc_lifecycle =
true`), because EDH's uninstaller then manages that VPC. The runbook's section "Teardown (reverse order)" prints the
exact commands.

> **Warning:** The destroy of `edh-on-aws/infra` stops at the run-records bucket,
> `<project_name>-<environment>-run-records-<account id>`, until you empty it. Emptying it deletes every run record,
> so copy the records you want to keep first.

1. Every user deletes their PAI desktops.
2. Clear the PAI subnets: set the components' AWS Batch compute to 0 vCPUs or
   [remove the components](#remove-a-component-from-training-before-you-destroy-it). Remove every other PAI host
   there, such as Cosmos or Arena hosts.
3. For each EKS connection, apply the EKS cluster's own Terraform folder with `edh_cluster_ids = []`. Then destroy
   `edh-on-aws/eks` (first command below).
4. Stop the Foundation from publishing the PAI subnets: move it back to its own network, or destroy it.
5. OP-T1, in EDH: detach the stacks from the PAI projects and retire the PAI stacks. Then deactivate the PAI
   projects and profiles, restore the Batch user list if you set one, and offboard the PAI users.
6. OP-T2: detach the PAI policies from EDH's roles, the guardrail last.
7. OP-T3: check that no network interface is left in the PAI subnets, then destroy `edh-on-aws/infra` (second
   command below).
8. OP-T4: if you created the S3 endpoint of step OP-N4, remove it with the runbook's AWS CLI command. Then remove
   the client entries and PAI's address range from EDH's network. With `edh-on-aws/operator`, its destroy (third
   command below) removes those two and any attachment left.
9. OP-T5: remove the VPC Block Public Access exclusions that EDH no longer needs, if you made any.

```bash
terraform -chdir=edh-on-aws/eks destroy -var-file=<cluster>.tfvars   # not tested live
terraform -chdir=edh-on-aws/infra destroy                           # not tested live
terraform -chdir=edh-on-aws/operator destroy                        # not tested live
```

Two safety locks set this order on purpose:

- The destroy in step 7 fails while a PAI policy is still attached to an EDH role.
- AWS refuses to remove PAI's address range while PAI subnets still exist in it.

The destroy of `edh-on-aws/infra` also cancels the reservations that it created. More:
[teardown in the operator README](../../operator/README.md#teardown).

## Next

- [Settings and choices](configuration.md)
- [The setup runbook, step by step](setup-steps.md)
- [Fix a problem](../troubleshooting.md)
