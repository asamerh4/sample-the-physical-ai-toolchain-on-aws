# EDH-side changes (`edh-on-aws/operator`)

EDH owns its VPC and IAM roles, so the PAI Toolchain's own Terraform, `edh-on-aws/infra`, never changes them.
Instead, it writes the changes it needs into the setup runbook, the file `<prefix>-<cluster_id>.bundle.md` that step 4
of the [one-time setup](../docs/one-time-setup.md#4-deploy-the-pai-toolchains-resources-next-to-edh) writes to
`edh-on-aws/infra/build/`. This folder applies the runbook's AWS changes exactly as written, with one
`terraform apply` and admin rights. `<prefix>` is `<project_name>-<environment>`, `physical-ai-dev` by default.

You run it once, in
[step 5 of the one-time setup](../docs/one-time-setup.md#5-connect-edhs-network-and-roles-to-the-pai-toolchain).
Come back here when the runbook's AWS steps change: after you turn on an optional part, for a policy revision swap,
or to remove the PAI Toolchain. The [setup runbook reference](../docs/reference/setup-steps.md) explains every step.

## What it changes

The guardrail is a deny-only policy that stops EDH's account-wide roles from changing the PAI Toolchain's tagged
resources ([the guardrail](../docs/reference/security.md#the-guardrail)). EDH's controller role starts desktops and
submits jobs. EDH's desktop role is the machine role that all desktops share.

The folder makes these changes, each named after its runbook section:

- OP-N1, in `network.tf`: adds the PAI Toolchain's address range to EDH's VPC, for the PAI Toolchain's own private
  subnets.
- OP-I1, in `iam.tf`: attaches the guardrail to EDH's controller role and to EDH's other roles with account-wide EC2
  rights.
- OP-I2, in `iam.tf`: attaches the Batch submit policy to EDH's controller role, when training through EDH is on.
- OP-I3, in `iam.tf`: attaches the desktop software read policy to EDH's desktop role and, with containers on, the
  ECR pull policy.
- OP-I4, in `iam.tf`, optional: attaches the run-records read policy to EDH's desktop role, for `pai edh runs` on
  desktops.
- OP-N8, in `prefix_lists.tf`: adds the ranges of `edh_clients_prefix_list_entries`, set in `edh-on-aws/infra`, to
  EDH's client allow-list `<cluster_id>-Clients-IP_V4`. That list holds the address ranges that may reach EDH's
  portal and desktops. This change has not run live yet.

The runbook's other steps use the EDH portal, `pai edh` commands or printed AWS CLI commands. One of them is the
recommended S3 endpoint for the PAI Toolchain's subnets (OP-N4).

## Apply the changes

Prerequisites:

- `edh-on-aws/infra` applied
- AWS credentials that may change EDH's VPC and IAM roles
- Terraform 1.10 or later. The folder itself accepts 1.9, but the example backend locks the state with an S3 lock
  file (`use_lockfile = true`), which needs 1.10.

Keep this folder's Terraform state in your own S3 bucket, apart from the state of `edh-on-aws/infra`. The S3 state
backend has not run live yet.

### 1. Point the state at your bucket

1. Go to the folder and create `backend.tf` from the example:

   ```bash
   cd edh-on-aws/operator
   cp backend.tf.example backend.tf
   ```

2. Edit `backend.tf` and set the bucket, the cluster id in the key, and the Region:

   ```hcl
   terraform {
     backend "s3" {
       bucket       = "<state bucket>"
       key          = "edh-on-aws/operator/<cluster id>.tfstate"
       region       = "<region>"
       use_lockfile = true
       encrypt      = true
     }
   }
   ```

### 2. Copy the runbook's inputs

The inputs file comes from `edh-on-aws/infra`. Edit nothing in it by hand: change `edh-on-aws/infra` instead, apply
it, and copy the new file here.

```bash
cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
```

### 3. Review the plan and apply

The plan should show only the runbook's steps. Each runbook step also prints AWS CLI commands, so use one way per
step, not both.

```bash
terraform init
terraform plan
```

When the plan looks right, apply it:

```bash
terraform apply
```

### 4. Check the result

These commands only read. `pai edh doctor --aws` simulates the guardrail with IAM. It also checks your EDH sign-in,
so the one-time setup runs it later, in [step 10](../docs/one-time-setup.md#10-sign-in-and-check).

```bash
pai edh doctor --aws
```

`pai edh admin bundle verify --aws` checks each attachment and its content, and exits 9 while a required step is
missing. It has not run live yet.

```bash
pai edh admin bundle verify --aws
```

In `edh-on-aws/operator`, this prints the digest of the runbook that the inputs came from, which is also shown at the
top of the runbook. It has not run live yet either.

```bash
terraform output applied_bundle_digest
```

## Safety checks

`terraform plan` and `terraform apply` stop when:

- a policy is not the PAI Toolchain's own, which means under the IAM path `/<project_name>/` and with a name that
  starts with `pai-`
- a policy's content no longer matches the runbook (`policy_sha256`)
- the EDH cluster is not in the account and Region of your credentials, or the inputs name a VPC other than the one
  in `/edh/<cluster_id>/configuration/VpcId`
- a client entry is not IPv4, or is wider than /8, such as `0.0.0.0/0`
- the prefix list is not `<cluster_id>-Clients-IP_V4`, or the new entries do not fit into it

## Swap a policy revision

The PAI Toolchain never edits a policy in place while an EDH role carries it. New content gets a new policy name,
called a revision: the 8-character suffix of the policy name. You need a swap when an update changes the guardrail or
the desktop read policy. The swap has not run live yet.

1. Keep the old revision while EDH's roles still carry it. Edit `edh-on-aws/infra/terraform.tfvars` and add it to
   the list for its policy, here the guardrail:

   ```hcl
   retained_guardrail_revisions = ["<old revision>"]
   ```

   For the desktop read policy, the list is `retained_desktop_read_revisions`.

2. Apply `edh-on-aws/infra`:

   ```bash
   terraform -chdir=edh-on-aws/infra apply
   ```

3. Attach the new revision next to the old one. Copy the new inputs file into `edh-on-aws/operator` and apply there:

   ```bash
   cd edh-on-aws/operator
   cp ../infra/build/<prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
   terraform apply
   ```

4. Check the new revision:

   ```bash
   pai edh admin bundle verify --aws
   ```

5. Detach the old revision, still in `edh-on-aws/operator`:

   ```bash
   terraform apply -var detach_superseded=true
   ```

6. Remove the old revision from the list in `edh-on-aws/infra/terraform.tfvars`, apply `edh-on-aws/infra`, and copy
   the new inputs file into `edh-on-aws/operator`.

## Remove the EDH-side changes

Remove the PAI Toolchain first, in the order of the runbook's teardown steps
([remove the PAI Toolchain from an EDH cluster](../docs/reference/operations.md#remove-the-pai-toolchain-from-an-edh-cluster)).
Once its desktops and compute are gone, these steps undo the changes on EDH's side. They have not run live yet.

1. Detach the PAI Toolchain's policies from EDH's roles with the runbook's `aws iam detach-role-policy` lines, the
   guardrail last (runbook section OP-T2). IAM refuses to delete a policy that is still attached, so
   `edh-on-aws/infra` cannot be destroyed before this.
2. Destroy `edh-on-aws/infra` (OP-T3).
3. If you created the S3 endpoint (OP-N4), remove it with the command that the runbook prints.
4. Destroy this folder (OP-T4). AWS refuses to remove the PAI Toolchain's address range while its subnets still exist
   in it, so this comes last. It removes the client entries, the address range and any attachment that is left.

   ```bash
   cd edh-on-aws/operator
   terraform destroy
   ```
