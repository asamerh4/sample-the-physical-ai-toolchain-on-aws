# edh-on-aws/operator: apply the EDH-side AWS changes of the one-time setup

Status (2026-12-21): [partly tested live](../README.md#validation-status). The apply ran live and made every change
in the table below except the client allow-list entries. The runbook check, the revision swap and the teardown have
no live run.

What you get: the AWS changes on the side of EDH (Engineering Development Hub) that PAI needs, made with one
`terraform apply`. You run it once, with admin rights, during the [one-time setup](../docs/one-time-setup.md).

PAI's own Terraform, `edh-on-aws/infra`, never changes anything that EDH owns. Instead, it writes a setup runbook into
`edh-on-aws/infra/build/`, and this folder applies the runbook's AWS changes exactly as written. Come back here when
the runbook's AWS steps change: after you turn on an optional part, for a policy revision swap, or to remove PAI.

## What it changes

The guardrail is a deny-only policy that stops EDH's account-wide roles from changing PAI's tagged resources. EDH's
controller role starts desktops and submits jobs. EDH's desktop role is the machine role that all desktops share.

| Change | Runbook step | File | Status |
|---|---|---|---|
| Adds PAI's address range to EDH's network (VPC), for PAI's own private subnets | OP-N1 | `network.tf` | tested live |
| Attaches the guardrail to EDH's controller role and to EDH's other roles with account-wide EC2 rights | OP-I1 | `iam.tf` | tested live, on eight EDH roles |
| Attaches the Batch submit policy to EDH's controller role, when training through EDH is on | OP-I2 | `iam.tf` | tested live |
| Attaches the desktop software read policy and, with containers on, the ECR pull policy to EDH's desktop role | OP-I3 | `iam.tf` | tested live |
| Optional: attaches the run-records read policy to EDH's desktop role, for `pai edh runs` on desktops | OP-I4 | `iam.tf` | tested live |
| Adds the ranges of `edh_clients_prefix_list_entries` (in `edh-on-aws/infra`) to EDH's client allow-list, `<cluster_id>-Clients-IP_V4` | OP-N8 | `prefix_lists.tf` | not tested live |

The client allow-list is the list of address ranges that may reach EDH's portal and desktops. The runbook's other
steps use the EDH portal, `pai edh` commands or printed AWS CLI commands. One of them is the recommended S3 endpoint
for PAI's subnets (OP-N4).

## Use

You need `edh-on-aws/infra` applied, AWS credentials that may change EDH's VPC and IAM roles, and Terraform 1.10 or
newer. Keep this folder's Terraform state in your own S3 bucket, apart from the state of `edh-on-aws/infra`. Fill in
the bucket, Region and cluster id in `backend.tf` before `terraform init`. `<prefix>` is
`<project_name>-<environment>`, `physical-ai-dev` by default.

The folder itself accepts Terraform 1.9. The example backend, though, locks the state with an S3 lock file
(`use_lockfile = true`), and that setting needs Terraform 1.10.

```bash
# tested live: init, plan and apply (the S3 state backend has no live run)
cd edh-on-aws/operator
cp backend.tf.example backend.tf          # once: your own state bucket
cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
terraform init
terraform plan                            # review: only the runbook's steps appear
terraform apply
```

Edit nothing in `bundle.auto.tfvars.json` by hand. Change `edh-on-aws/infra` instead, apply it, and copy the new
inputs file here. Each runbook step also prints AWS CLI commands: use one way per step, not both.

Then check the result. These commands only read:

```bash
pai edh doctor --aws                       # tested live: simulates the guardrail with IAM
pai edh admin bundle verify --aws          # not tested live: checks each attachment and its content
terraform output applied_bundle_digest     # not tested live: run it in edh-on-aws/operator
```

`doctor --aws` also checks your EDH sign-in, so the one-time setup runs it later, in
[Sign in and check the whole setup](../docs/one-time-setup.md#sign-in-and-check-the-whole-setup). In the live test,
its 29 checks passed. `bundle verify --aws` exits 9 while a required step is missing. `applied_bundle_digest` is the
digest of the runbook that these inputs came from, shown at the top of the runbook.

## Safety checks

`terraform plan` and `terraform apply` stop when:

- a policy is not PAI's own: under the IAM path `/<project_name>/`, with a name that starts with `pai-`;
- a policy's content no longer matches the runbook (`policy_sha256`);
- the EDH cluster is not in the account and Region of your credentials, or the inputs name a VPC other than the one
  in `/edh/<cluster_id>/configuration/VpcId`;
- a client entry is not IPv4, or is wider than /8 (such as `0.0.0.0/0`);
- the prefix list is not `<cluster_id>-Clients-IP_V4`, or the new entries do not fit into it.

<a id="policy-revision-swaps"></a>

## Policy revision swaps (not tested live)

PAI never edits a policy in place while an EDH role carries it. New content gets a new policy name, called a
revision. You need a swap when a PAI update changes the guardrail or the desktop read policy. It has five steps:

1. In `edh-on-aws/infra`, add the old revision to `retained_guardrail_revisions` or
   `retained_desktop_read_revisions`, and apply. The revision is the 8-character suffix of the policy name.
2. In `edh-on-aws/operator`, copy the new inputs file and run `terraform apply`. It attaches the new revision next to
   the old one.
3. Check the new revision with `pai edh admin bundle verify --aws`.
4. In `edh-on-aws/operator`, run `terraform apply -var detach_superseded=true`. It detaches the old revision.
5. Remove the old revision from the list in `edh-on-aws/infra`, apply, and copy the new inputs file into
   `edh-on-aws/operator`.

<a id="teardown"></a>

## Teardown (not tested live)

Remove PAI first, in the order of the runbook's teardown steps
([remove PAI from an EDH cluster](../docs/reference/operations.md#remove-pai-from-an-edh-cluster)). These steps touch
EDH's side, once PAI's desktops and compute are gone:

1. Detach PAI's policies from EDH's roles with the runbook's `aws iam detach-role-policy` lines, the guardrail last
   (runbook step OP-T2). IAM refuses to delete a policy that is still attached, so `edh-on-aws/infra` cannot be
   destroyed before this.
2. Destroy `edh-on-aws/infra` (OP-T3).
3. If you created the S3 endpoint (OP-N4), remove it with the command that the runbook prints.
4. Destroy this folder (OP-T4). AWS refuses to remove PAI's address range while PAI subnets still exist in it, so
   this comes last.

```bash
terraform destroy                          # not tested live: run it in edh-on-aws/operator
```

It removes the client entries, the address range and any attachment that is left.

## Next

- [Connect PAI to EDH once: the one-time setup](../docs/one-time-setup.md)
- [The setup runbook, step by step](../docs/reference/setup-steps.md)
- [How the guardrail protects PAI's resources](../docs/reference/security.md#the-guardrail)
