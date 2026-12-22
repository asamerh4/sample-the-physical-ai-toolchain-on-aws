# Steps OP-I1 to OP-I4: attach PAI's policies to EDH roles. Only PAI policies are accepted (variables.tf),
# and each one must still have exactly the content the bundle was rendered with (policy_sha256).
#
# Revision swap: a new bundle revision lists the previous revision in superseded_policy_arns. Apply once with
# detach_superseded = false (the new revision is attached next to the old one), verify it (pai edh admin bundle
# verify --aws), then apply with detach_superseded = true to detach the old one.

locals {
  attachments = merge([
    for a in var.policy_attachments : merge(
      a.required || var.attach_recommended ? { "${a.role_name}|${a.policy_arn}" = { role = a.role_name, policy_arn = a.policy_arn, step_id = a.step_id } } : {},
      var.detach_superseded ? {} : { for p in a.superseded_policy_arns : "${a.role_name}|${p}" => { role = a.role_name, policy_arn = p, step_id = a.step_id } }
    )
  ]...)

  # A policy attached to several EDH roles (the guardrail) is listed once per role, always with the same hash.
  expected_sha256_lists = { for a in var.policy_attachments : a.policy_arn => a.policy_sha256... if a.policy_sha256 != null }
  expected_sha256       = { for arn, hashes in local.expected_sha256_lists : arn => distinct(hashes)[0] }
}

# The roles must exist, and the policies must exist with the reviewed content (read only).
data "aws_iam_role" "target" {
  for_each = toset([for a in values(local.attachments) : a.role])
  name     = each.value
}

data "aws_iam_policy" "pai" {
  for_each = toset([for a in var.policy_attachments : a.policy_arn])
  arn      = each.value
}

resource "aws_iam_role_policy_attachment" "pai" {
  for_each = local.attachments

  role       = data.aws_iam_role.target[each.value.role].name
  policy_arn = each.value.policy_arn

  lifecycle {
    precondition {
      condition = !contains(keys(local.expected_sha256), each.value.policy_arn) || (
        sha256(jsonencode(jsondecode(data.aws_iam_policy.pai[each.value.policy_arn].policy))) == local.expected_sha256[each.value.policy_arn]
      )
      error_message = "Step ${each.value.step_id}: ${each.value.policy_arn} no longer has the content this bundle was rendered with. Ask the PAI administrator for a new bundle revision before attaching it."
    }
  }

  depends_on = [terraform_data.bundle_matches_cluster]
}
