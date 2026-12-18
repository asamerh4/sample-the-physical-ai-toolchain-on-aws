# edh-on-aws/operator: the AWS steps of the one-time setup, never applied by PAI automation

This Terraform root makes the AWS changes on the EDH side that the PAI integration needs. Whoever installs EDH and
PAI in the account applies it once, as part of the one-time setup, with AWS credentials that may change EDH's VPC and
roles, and keeps its state in their own backend. There is no ongoing operator role: after the setup, users do
everything themselves. PAI's Terraform (`edh-on-aws/infra`) never writes anything that EDH owns; it renders the
one-time setup instead (a runbook and its steps), and this root applies the AWS-resource steps of it exactly as
rendered.

| Bundle step | What this root does | File |
|---|---|---|
| OP-N1 | Associates the PAI secondary CIDR with the EDH VPC. PAI then creates its own private subnets in it. | `network.tf` |
| OP-I1 | Attaches the PAI guardrail (deny only) to EDH's controller role and the recommended EDH roles. | `iam.tf` |
| OP-I2 | Attaches the PAI Batch submit policy to EDH's controller role (only when the front door is on). | `iam.tf` |
| OP-I3 | Attaches the PAI desktop policies to EDH's desktop role: the read-only ECR pull policy (with `enable_desktop_containers` in `edh-on-aws/infra`) and the desktop software read policy, which lets the PAI documents read their settings parameter and runtime library (with `enable_desktop_software`). | `iam.tf` |
| OP-I4 | Optional: attaches the read-only policy for PAI run records and run outputs to EDH's desktop role, for `pai edh runs` on desktops without IAM Identity Center (with the job catalog in `edh-on-aws/infra`). | `iam.tf` |
| OP-N8 | Adds client CIDRs to EDH's `<cluster_id>-Clients-IP_V4` prefix list (never `0.0.0.0/0`). | `prefix_lists.tf` |

The other steps of the setup (the desktop project and its budget, users and groups, overlays, account settings,
optional PAI images and stacks) use the EDH admin portal, `pai edh` commands with an EDH administrator's own
short-lived token, or the AWS CLI commands printed in the runbook.

## Use

`edh-on-aws/infra` writes three files into `edh-on-aws/infra/build/`: the runbook
(`<prefix>-<cluster_id>.bundle.md`), the steps (`.bundle.json`) and the inputs of this root
(`.operator.tfvars.json`).

```bash
cp backend.tf.example backend.tf          # once: your own state bucket
cp <prefix>-<cluster_id>.operator.tfvars.json bundle.auto.tfvars.json
terraform init
terraform plan                            # review: only the bundle's steps appear
terraform apply
terraform output applied_bundle_digest    # the revision and digest that this apply implemented
```

Then check the setup, read only: `pai edh admin bundle verify --aws`. Besides each attachment it simulates EDH's
controller role with IAM's policy simulator (step OP-I1.1): a launch into a `pai:protected` capacity reservation is
denied unless the reservation is also tagged `pai:capacity-use=edh-desktops`, and cancelling, modifying or re-tagging
a reservation for desktops stays denied.

Safety checks built into the root:

- Only PAI policies can be attached: every policy ARN must be under the IAM path `/<project_name>/` with a name
  starting with `pai-`. AWS managed policies and any other customer policy are refused.
- Each policy must still have exactly the content the bundle was rendered with (`policy_sha256`), so a policy that
  changed after the bundle was rendered is not attached.
- The bundle must match the cluster: same account, and the VPC that `/edh/<cluster_id>/configuration/VpcId` names.
- Client prefix-list entries must be IPv4 CIDRs of /8 or longer; `0.0.0.0/0` is refused.

## Policy revision swaps

PAI never edits a policy that an EDH role carries. When a PAI release changes the content of a PAI policy, PAI
creates a new revision (a new policy name) and the next bundle lists the previous one as superseded. This repeats
step OP-I1 once for the new revision:

1. `terraform apply` with the new inputs: the new revision is attached next to the old one.
2. `pai edh admin bundle verify --aws` verifies it.
3. `terraform apply -var detach_superseded=true`: the superseded revision is detached.

## Teardown

Remove PAI first (the bundle's OP-T steps), then `terraform destroy` here: it detaches the policies and
disassociates the CIDR. AWS refuses the disassociation while PAI subnets still exist in it.
