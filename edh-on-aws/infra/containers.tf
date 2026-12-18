# =============================================================================
# Containers on EDH desktops: the read-only ECR pull policy for EDH's desktop role (bundle step OP-I3, optional).
#
# EDH desktops share EDH's VdiNodeIAMRole. With this policy attached, `pai edh container pull` works on a desktop
# without the user's own AWS sign-in: ecr:GetAuthorizationToken (no resource-level form) and the three pull
# actions on repository/<prefix>/*, nothing else (no push, delete or listing). The document is
# ../containers/ecr-pull-policy.json, rendered for this account, Region and repository prefix: the same file that
# `pai edh container policy` prints, so both stay one document.
#
# PAI creates the policy and never attaches it: the one-time setup attaches it to EDH's desktop role (OP-I3, for
# example through ../operator), and detaches it in the teardown (OP-T2). Like the other PAI policies, a content
# change creates a new revision (a new name) next to the old one, so an attached policy never changes unseen.
# =============================================================================

locals {
  desktop_ecr_prefix = coalesce(var.desktop_ecr_repository_prefix, var.project_name)

  desktop_ecr_policy_json = var.enable_desktop_containers ? jsonencode(jsondecode(
    replace(replace(replace(replace(file("${path.module}/../containers/ecr-pull-policy.json"),
      "<partition>", local.partition), "<region>", var.aws_region), "<account-id>", local.account_id),
    "<repository-prefix>", local.desktop_ecr_prefix)
  )) : null
  desktop_ecr_policy_revision = var.enable_desktop_containers ? substr(sha256(local.desktop_ecr_policy_json), 0, 8) : null
  desktop_ecr_policy_name     = var.enable_desktop_containers ? "pai-edh-desktop-ecr-read-${var.edh_cluster_id}-${local.desktop_ecr_policy_revision}" : null
  # Known at plan time, so the bundle names the exact ARN before the policy exists.
  desktop_ecr_policy_arn = var.enable_desktop_containers ? "arn:${local.partition}:iam::${local.account_id}:policy/${var.project_name}/${local.desktop_ecr_policy_name}" : null
}

resource "aws_iam_policy" "desktop_ecr_read" {
  count = var.enable_desktop_containers ? 1 : 0

  name        = local.desktop_ecr_policy_name
  path        = "/${var.project_name}/"
  description = "Read-only pulls of PAI container images (repository/${local.desktop_ecr_prefix}/*) for the desktops of EDH cluster ${var.edh_cluster_id}. Attached to EDH's desktop role in the one-time setup (step OP-I3); never attached by PAI."
  policy      = local.desktop_ecr_policy_json
  tags        = merge(local.common_tags, { "pai:policy-revision" = local.desktop_ecr_policy_revision })

  lifecycle {
    create_before_destroy = true
    # The description is informational: a reworded one must not replace a policy that EDH's role carries.
    ignore_changes = [description]
  }
}
