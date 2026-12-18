# =============================================================================
# Guardrail: a deny-only managed policy for EDH's roles (bundle step OP-I1).
#
# EDH's controller role may stop, terminate and modify instances, tag volumes, network interfaces and
# instances, cancel capacity reservations and change Auto Scaling groups across the whole account, not only
# in the EDH VPC, and some EDH roles may deregister images account-wide. This policy takes PAI-owned resources
# out of that reach: an EDH role that carries it can no longer stop, terminate, modify, delete or re-tag anything
# tagged pai:protected=true, deregister or disable a pai:protected image, launch into pai:protected subnets, run
# remote commands on pai:protected instances, or add or remove the pai:protected key on any resource. It allows
# nothing, so attaching it never widens an EDH role.
#
# Reserved desktops: EDH launches them with its controller role into PAI's targeted reservations (odcr.tf).
# DenyLaunchIntoPaiReservations denies launches into every pai:protected reservation except those also tagged
# pai:capacity-use=edh-desktops. A reservation without that tag stays denied: IAM treats a missing key as "not
# equal". Cancelling, modifying and re-tagging stay denied for every pai:protected reservation, those for
# desktops included (DenyEc2ChangesToPaiProtectedResources), so EDH can never grant itself the exemption.
# Bundle step OP-I1.1 proves both directions by IAM policy simulation before the first reserved desktop.
#
# PAI creates the policy and never attaches it: the one-time setup attaches it to the controller role (and
# should to EDH roles named in guardrail_extra_role_names), with admin rights on EDH's roles. The PAI network
# release waits for the attachment (ssm.tf).
#
# Immutable revisions: the policy name ends in the first 8 hex characters of the document's SHA-256, and a
# revision is never edited after creation. A content change creates a new revision next to the old one, so
# an attached revision never changes an EDH role's rights unseen. Keep the previous revision in
# retained_guardrail_revisions until the attachment has been swapped (OP-I1 once more).
# =============================================================================

locals {
  guardrail_name_base = "pai-edh-guardrail-${local.prefix}"
  guardrail_path      = "/${var.project_name}/"

  pai_protected_condition = {
    StringEquals = { "aws:ResourceTag/pai:protected" = "true" }
  }

  guardrail_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "DenyEc2ChangesToPaiProtectedResources"
        Effect = "Deny"
        Action = [
          "ec2:Stop*", "ec2:Terminate*", "ec2:Reboot*",
          "ec2:Delete*", "ec2:Modify*", "ec2:Reset*", "ec2:Update*",
          "ec2:Attach*", "ec2:Detach*", "ec2:Associate*", "ec2:Disassociate*", "ec2:Replace*",
          "ec2:Authorize*", "ec2:Revoke*", "ec2:Cancel*", "ec2:Reject*",
          "ec2:CreateImage", "ec2:CreateSnapshot", "ec2:CreateSnapshots", "ec2:CreateRoute",
          "ec2:CreateLaunchTemplateVersion", "ec2:CreateTags",
          "ec2:DeregisterImage", "ec2:DisableImage", "ec2:DisableImageDeprecation",
          "ec2:DisableImageDeregistrationProtection",
        ]
        Resource  = "*"
        Condition = local.pai_protected_condition
      },
      {
        Sid      = "DenyLaunchesIntoPaiProtectedSubnets"
        Effect   = "Deny"
        Action   = ["ec2:RunInstances", "ec2:CreateNetworkInterface"]
        Resource = "arn:${local.partition}:ec2:*:${local.account_id}:subnet/*"
        # Scoped to subnets, so that it never denies a reserved desktop's launch through its reservation.
        Condition = local.pai_protected_condition
      },
      {
        # Reserved desktops: EDH launches them with its controller role into PAI's targeted reservations, so a
        # reservation tagged pai:capacity-use=edh-desktops stays usable; launches into every other pai:protected
        # reservation are denied (both conditions must hold for the deny). Cancelling, modifying and re-tagging
        # stay denied for all of them (first statement).
        Sid      = "DenyLaunchIntoPaiReservations"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:${local.partition}:ec2:*:${local.account_id}:capacity-reservation/*"
        Condition = {
          StringEquals    = { "aws:ResourceTag/pai:protected" = "true" }
          StringNotEquals = { "aws:ResourceTag/pai:capacity-use" = "edh-desktops" }
        }
      },
      {
        Sid    = "DenyAutoScalingChangesToPaiProtectedGroups"
        Effect = "Deny"
        Action = [
          "autoscaling:Update*", "autoscaling:Delete*", "autoscaling:Detach*", "autoscaling:Attach*",
          "autoscaling:Set*", "autoscaling:Terminate*", "autoscaling:Suspend*", "autoscaling:Resume*",
          "autoscaling:Put*", "autoscaling:Enter*", "autoscaling:Exit*", "autoscaling:*InstanceRefresh",
          "autoscaling:CompleteLifecycleAction", "autoscaling:CreateOrUpdateTags",
        ]
        Resource  = "*"
        Condition = local.pai_protected_condition
      },
      {
        # EKS managed node groups of PAI's clusters (named <prefix>-*) cannot carry pai:protected on their
        # Auto Scaling groups; EKS tags those groups with the cluster name instead.
        Sid    = "DenyAutoScalingChangesToPaiEksNodeGroups"
        Effect = "Deny"
        Action = [
          "autoscaling:Update*", "autoscaling:Delete*", "autoscaling:Detach*", "autoscaling:Attach*",
          "autoscaling:Set*", "autoscaling:Terminate*", "autoscaling:Suspend*", "autoscaling:Put*",
          "autoscaling:CreateOrUpdateTags",
        ]
        Resource  = "*"
        Condition = { StringLike = { "aws:ResourceTag/eks:cluster-name" = "${local.prefix}-*" } }
      },
      {
        Sid       = "DenyRemoteCommandsOnPaiProtectedInstances"
        Effect    = "Deny"
        Action    = ["ssm:SendCommand", "ssm:StartSession"]
        Resource  = "arn:${local.partition}:ec2:*:${local.account_id}:instance/*"
        Condition = local.pai_protected_condition
      },
      {
        Sid       = "DenyChangesToThePaiProtectedTagKey"
        Effect    = "Deny"
        Action    = ["ec2:CreateTags", "ec2:DeleteTags", "autoscaling:CreateOrUpdateTags", "autoscaling:DeleteTags"]
        Resource  = "*"
        Condition = { "ForAnyValue:StringEquals" = { "aws:TagKeys" = ["pai:protected"] } }
      },
    ]
  }

  guardrail_policy_json = jsonencode(local.guardrail_policy)
  guardrail_sha256      = sha256(local.guardrail_policy_json)
  guardrail_revision    = substr(local.guardrail_sha256, 0, 8)
  guardrail_revisions   = toset(concat([local.guardrail_revision], var.retained_guardrail_revisions))

  guardrail_policy_name = "${local.guardrail_name_base}-${local.guardrail_revision}"
  # Known at plan time, so the bundle can show the exact ARN before the policy exists.
  guardrail_policy_arn = "arn:${local.partition}:iam::${local.account_id}:policy${local.guardrail_path}${local.guardrail_policy_name}"
  guardrail_superseded_policy_arns = [
    for r in sort(var.retained_guardrail_revisions) :
    "arn:${local.partition}:iam::${local.account_id}:policy${local.guardrail_path}${local.guardrail_name_base}-${r}"
    if r != local.guardrail_revision
  ]

  # The roles that carry the current revision: the controller role always, plus the extra roles.
  guardrail_role_names = distinct(compact(concat([local.edh_controller_role_name], var.guardrail_extra_role_names)))

  guardrail_attached_to_controller = local.edh_ready ? contains(
    [for p in data.aws_iam_role_policy_attachments.edh_controller[0].attached_policies : p.policy_arn],
    local.guardrail_policy_arn
  ) : false
  guardrail_missing_on_extra_roles = [
    for name, d in data.aws_iam_role_policy_attachments.guardrail_extra : name
    if !contains([for p in d.attached_policies : p.policy_arn], local.guardrail_policy_arn)
  ]
  guardrail_superseded_still_attached = local.edh_ready ? [
    for arn in local.guardrail_superseded_policy_arns : arn
    if contains([for p in data.aws_iam_role_policy_attachments.edh_controller[0].attached_policies : p.policy_arn], arn)
  ] : []
}

resource "aws_iam_policy" "guardrail" {
  for_each = local.guardrail_revisions

  name        = "${local.guardrail_name_base}-${each.key}"
  path        = local.guardrail_path
  description = "PAI guardrail (deny only): EDH roles that carry it cannot change, delete or re-tag resources tagged pai:protected. Attached in the one-time setup (bundle step OP-I1); never attached by PAI."
  policy      = local.guardrail_policy_json
  tags        = merge(local.common_tags, { "pai:policy-revision" = each.key })

  lifecycle {
    # A revision never changes after creation; new content is a new revision (a new name).
    ignore_changes = [policy, description]
  }
}
