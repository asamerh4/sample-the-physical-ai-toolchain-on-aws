# =============================================================================
# IAM for the PAI desktop software: the user policy and the desktop read policy. Both are created unattached;
# PAI never attaches them. The one-time setup attaches the user policy to the PAI users' permission set or roles
# (bundle step OP-A1) and the desktop read policy to EDH's desktop role (bundle step OP-I3).
#
# User policy pai-<environment>-edh-<cluster_id>-desktop-user (path /<project_name>/; every PAI policy is named pai-*,
# so the one-time setup's deny of policy changes (OP-A3) and the operator root's attachment check cover them). A PAI user runs the PAI documents
# with their own AWS identity, so CloudTrail shows who sent every command. The policy gates the operation and the
# resource:
#   - the operation: ssm:SendCommand with the exact PAI user documents (never the image documents, never
#     document/*, never an AWS-* document);
#   - the resource: instances that EDH tagged edh:ClusterId = <cluster_id> and edh:NodeType = dcv_node (StringEquals,
#     because one cluster id can be the prefix of another). In the owner scope also edh:JobOwner = the caller's
#     principal tag, for principals of desktop_owner_principal_arn_patterns only; a missing tag matches nothing.
#     EDH sets these tags at launch, and the policy denies every edh:* tag change.
# IAM evaluates the document and the instance of a request separately, so the instance grant would also authorize
# any other document that the caller's other policies allow. NoOtherDocuments (on by default) closes that: it denies
# SendCommand with every document outside this root's document names, S3 output and other accounts' documents
# included. The other denies keep the desktops free of shells (Session Manager, whose ssm-user gets passwordless
# sudo, and EC2 Instance Connect) and keep the documents, the settings parameter and the log group unchanged by
# anyone but the PAI deployer. A policy cannot take away rights granted elsewhere: a principal that also holds broad
# Systems Manager or EC2 rights can still reach the desktops through them, so give PAI users a dedicated permission
# set with this policy and without such rights.
# Never granted: iam:PassRole, S3 output, ssm:StartSession, sending AWS-RunShellScript or the image documents, and
# any EDH-owned resource. The three Run Command read actions have no resource types (allow_run_command_reads).
#
# Desktop read policy pai-<environment>-edh-<cluster_id>-desktop-read-<revision>, for EDH's desktop role. Every desktop and
# every local account on a desktop share that role, so the policy holds read-only, non-secret grants only: the
# settings parameter (the release floor that every document checks), the runtime library document (shared code
# that the documents read and check by SHA-256), the one Isaac Sim mirror object and the one pai CLI source archive
# of a private fork when configured, and logs:DescribeLogGroups on request. It never holds ssm:SendCommand: IAM has no
# condition key that names the target instance, so a desktop role cannot be limited to "itself", and any desktop
# account could then run the documents on every other desktop. The read-only ECR pull for PAI images (the
# isaaclab-image add-on) is the separate policy of containers.tf, attached in the same step. Like the guardrail,
# the read policy is revisioned: a content change creates a new policy name, so an attached revision never changes
# EDH's role unseen; keep the previous one in retained_desktop_read_revisions until the attachment is swapped.
# =============================================================================

locals {
  dsw_opts = var.desktop_user_policy_options

  # Owner scope wherever the principal tag that carries the EDH user name is configured, unless set explicitly.
  dsw_scope       = var.desktop_software_scope != null ? var.desktop_software_scope : (var.desktop_owner_principal_tag != "" ? "owner" : "cluster")
  dsw_owner_scope = local.dsw_scope == "owner"
  # IAM Identity Center creates its roles under the path /aws-reserved/sso.amazonaws.com/ (with a Region segment for
  # some instances), and they trust only Identity Center's own sign-in.
  dsw_owner_principal_arn_patterns = var.desktop_owner_principal_arn_patterns != null ? var.desktop_owner_principal_arn_patterns : [
    "arn:${local.partition}:iam::${local.account_id}:role/aws-reserved/sso.amazonaws.com/*",
  ]

  dsw_parameter_arn        = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.dsw_parameter_name}"
  dsw_log_group_arn        = "arn:${local.partition}:logs:${var.aws_region}:${local.account_id}:log-group:${local.dsw_log_group_name}"
  dsw_desktop_instance_arn = "arn:${local.partition}:ec2:${var.aws_region}:${local.account_id}:instance/*"
  dsw_any_instance_arn     = "arn:${local.partition}:ec2:*:${local.account_id}:instance/*"
  dsw_managed_instance_arn = "arn:${local.partition}:ssm:*:${local.account_id}:managed-instance/*"

  # The desktops a PAI user may send the documents to: EDH's tags, set by EDH at launch.
  dsw_desktop_condition = merge(
    {
      StringEquals = merge(
        {
          "ssm:resourceTag/edh:ClusterId" = var.edh_cluster_id
          "ssm:resourceTag/edh:NodeType"  = "dcv_node"
        },
        local.dsw_owner_scope ? { "ssm:resourceTag/edh:JobOwner" = "$${aws:PrincipalTag/${var.desktop_owner_principal_tag}}" } : {},
      )
    },
    local.dsw_owner_scope ? { ArnLike = { "aws:PrincipalArn" = local.dsw_owner_principal_arn_patterns } } : {},
  )

  # --- User policy ---

  # PAI policies are named pai-*: OP-A3 denies policy-version changes on policy/<project_name>/pai-*, and the
  # operator root attaches nothing else.
  dsw_policy_prefix    = "pai-${var.environment}-edh-${var.edh_cluster_id}-desktop"
  dsw_user_policy_name = "${local.dsw_policy_prefix}-user"
  dsw_user_policy_arn  = "arn:${local.partition}:iam::${local.account_id}:policy/${var.project_name}/${local.dsw_user_policy_name}"

  dsw_user_statements = concat(
    [
      {
        Sid      = "RunPaiDesktopDocuments"
        Effect   = "Allow"
        Action   = "ssm:SendCommand"
        Resource = local.dsw_user_document_arns
      },
      {
        Sid       = local.dsw_owner_scope ? "OnlyOwnDesktopsOfThisCluster" : "OnlyDesktopsOfThisCluster"
        Effect    = "Allow"
        Action    = "ssm:SendCommand"
        Resource  = local.dsw_desktop_instance_arn
        Condition = local.dsw_desktop_condition
      },
    ],
    # AWS asks for this companion when a SendCommand policy uses global condition keys. It covers the PAI documents
    # only, so it never widens which instances a request may reach.
    local.dsw_owner_scope && local.dsw_opts.via_aws_service_companion ? [
      {
        Sid       = "RunPaiDesktopDocumentsViaAwsServices"
        Effect    = "Allow"
        Action    = "ssm:SendCommand"
        Resource  = local.dsw_user_document_arns
        Condition = { Bool = { "aws:ViaAWSService" = "true" } }
      },
    ] : [],
    # No resource types: these read every command of the account and Region (allow_run_command_reads).
    local.dsw_opts.allow_run_command_reads ? [
      {
        Sid      = "ReadRunState"
        Effect   = "Allow"
        Action   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ssm:ListCommands"]
        Resource = "*"
      },
    ] : [],
    [
      {
        # Read-only, so the name pattern of this root's documents is enough; it keeps the policy within IAM's size
        # limit for long project, environment and cluster names. SendCommand above keeps the exact ARNs.
        Sid      = "ReadPaiDocuments"
        Effect   = "Allow"
        Action   = ["ssm:DescribeDocument", "ssm:DescribeDocumentPermission", "ssm:GetDocument", "ssm:ListDocumentVersions"]
        Resource = local.dsw_document_arn_pattern
      },
      {
        Sid      = "ReadPaiDesktopSettings"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = local.dsw_parameter_arn
      },
      {
        Sid      = "ReadInstallLogStreams"
        Effect   = "Allow"
        Action   = "logs:GetLogEvents"
        Resource = "${local.dsw_log_group_arn}:log-stream:*"
      },
      {
        Sid      = "ReadInstallLogGroup"
        Effect   = "Allow"
        Action   = ["logs:DescribeLogStreams", "logs:FilterLogEvents"]
        Resource = [local.dsw_log_group_arn, "${local.dsw_log_group_arn}:*"]
      },
    ],
    # No resource types: it could cancel any command of the account and Region, EDH's own included.
    local.dsw_opts.allow_cancel_command ? [
      {
        Sid      = "CancelUndeliveredCommands"
        Effect   = "Allow"
        Action   = "ssm:CancelCommand"
        Resource = "*"
      },
    ] : [],
    local.dsw_opts.deny_non_pai_documents ? [
      {
        Sid         = "NoOtherDocuments"
        Effect      = "Deny"
        Action      = "ssm:SendCommand"
        NotResource = [local.dsw_document_arn_pattern, local.dsw_any_instance_arn, local.dsw_managed_instance_arn]
      },
    ] : [],
    local.dsw_opts.deny_start_session ? [
      {
        # Every node of the cluster, desktops and login nodes alike. aws:ResourceTag covers both services.
        Sid       = "NoShellSessionsOnClusterNodes"
        Effect    = "Deny"
        Action    = ["ec2-instance-connect:SendSSHPublicKey", "ec2-instance-connect:SendSerialConsoleSSHPublicKey", "ssm:StartSession"]
        Resource  = local.dsw_any_instance_arn
        Condition = { StringEquals = { "aws:ResourceTag/edh:ClusterId" = var.edh_cluster_id } }
      },
    ] : [],
    local.dsw_opts.deny_edh_tag_changes ? [
      {
        Sid       = "NoChangesToEdhTags"
        Effect    = "Deny"
        Action    = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource  = "*"
        Condition = { "ForAnyValue:StringLike" = { "aws:TagKeys" = ["edh:*"] } }
      },
    ] : [],
    local.dsw_opts.deny_desktop_software_changes ? [
      {
        # Only the PAI deployer changes, re-shares or deletes the documents (and their default version), the settings
        # parameter and the log group. The wildcards widen a deny, never a grant: *KmsKey is Associate and Disassociate,
        # *RetentionPolicy Put and Delete, UpdateDocument* the content, default version and metadata,
        # *ResourcePolicy Put and Delete, DeleteParameter* one or many, *LabelParameterVersion Label and Unlabel.
        Sid    = "NoChangesToPaiDesktopSoftware"
        Effect = "Deny"
        Action = [
          "logs:*KmsKey", "logs:*RetentionPolicy", "logs:DeleteLogGroup",
          "ssm:*LabelParameterVersion", "ssm:*ResourcePolicy", "ssm:CreateDocument", "ssm:DeleteDocument",
          "ssm:DeleteParameter*", "ssm:ModifyDocumentPermission", "ssm:PutParameter", "ssm:UpdateDocument*",
        ]
        Resource = [local.dsw_document_arn_pattern, local.dsw_parameter_arn, local.dsw_log_group_arn, "${local.dsw_log_group_arn}:*"]
      },
    ] : [],
  )

  dsw_user_policy_json = jsonencode({ Version = "2012-10-17", Statement = local.dsw_user_statements })

  # --- Desktop read policy (EDH's shared desktop role) ---

  # The one mirror object and the one pai CLI archive as s3:GetObject resources (their patterns admit no IAM
  # wildcard).
  dsw_mirror_object_arn    = var.isaacsim_archive_mirror_s3_uri == "" ? null : "arn:${local.partition}:s3:::${trimprefix(var.isaacsim_archive_mirror_s3_uri, "s3://")}"
  dsw_pai_cli_artifact_arn = var.pai_cli_artifact_s3_uri == "" ? null : "arn:${local.partition}:s3:::${trimprefix(var.pai_cli_artifact_s3_uri, "s3://")}"

  dsw_read_statements = concat(
    [
      {
        # AmazonSSMManagedInstanceCore already allows it; named here for desktop roles without that policy.
        Sid      = "ReadPaiDesktopSettings"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = local.dsw_parameter_arn
      },
    ],
    local.dsw_runtime_document_arn != null ? [
      {
        # The first step of the setup, add-on and image-prepare documents reads the runtime library and refuses it
        # unless its SHA-256 matches the value pinned in that step. AmazonSSMManagedInstanceCore allows it too.
        Sid      = "ReadPaiDesktopRuntime"
        Effect   = "Allow"
        Action   = "ssm:GetDocument"
        Resource = local.dsw_runtime_document_arn
      },
    ] : [],
    local.dsw_mirror_object_arn != null ? [
      {
        # Pinned by SHA-256 in the documents: the mirror cannot change what is installed.
        Sid      = "ReadIsaacSimArchiveMirror"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = local.dsw_mirror_object_arn
      },
    ] : [],
    local.dsw_pai_cli_artifact_arn != null ? [
      {
        # A private fork's pai CLI source archive: pinned by SHA-256 and by its git commit in the documents.
        Sid      = "ReadPaiCliSourceArchive"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = local.dsw_pai_cli_artifact_arn
      },
    ] : [],
    var.desktop_read_describe_log_groups ? [
      {
        Sid      = "DescribeLogGroupsForCommandOutput"
        Effect   = "Allow"
        Action   = "logs:DescribeLogGroups"
        Resource = "*"
      },
    ] : [],
  )

  dsw_read_policy_json      = jsonencode({ Version = "2012-10-17", Statement = local.dsw_read_statements })
  dsw_read_policy_revision  = substr(sha256(local.dsw_read_policy_json), 0, 8)
  dsw_read_policy_name_base = "${local.dsw_policy_prefix}-read"
  dsw_read_policy_name      = "${local.dsw_read_policy_name_base}-${local.dsw_read_policy_revision}"
  # Known at plan time, so the bundle can name the exact ARN before the policy exists.
  dsw_read_policy_arn = "arn:${local.partition}:iam::${local.account_id}:policy/${var.project_name}/${local.dsw_read_policy_name}"
  dsw_read_revisions  = local.dsw_enabled ? toset(concat([local.dsw_read_policy_revision], var.retained_desktop_read_revisions)) : toset([])
  dsw_read_superseded_policy_arns = [
    for r in sort(var.retained_desktop_read_revisions) :
    "arn:${local.partition}:iam::${local.account_id}:policy/${var.project_name}/${local.dsw_read_policy_name_base}-${r}"
    if r != local.dsw_read_policy_revision
  ]
}

resource "aws_iam_policy" "desktop_user" {
  count = local.dsw_enabled ? 1 : 0

  name        = local.dsw_user_policy_name
  path        = "/${var.project_name}/"
  description = "PAI desktop software for EDH cluster ${var.edh_cluster_id}: run the PAI SSM documents on the cluster's desktops (or only the caller's own, in the owner scope) with the caller's own identity, and read their state and logs. Attached in the one-time setup (bundle step OP-A1); never attached by PAI."
  policy      = local.dsw_user_policy_json
  tags        = local.dsw_tags

  lifecycle {
    # The description is informational: a reworded one must not replace a policy that permission sets reference.
    ignore_changes = [description]

    precondition {
      # Without rendered documents the documents' own check (terraform_data.desktop_documents) explains what to do.
      condition     = !local.dsw_manifest_ok || length(local.dsw_user_document_arns) > 0
      error_message = "The user policy needs at least one PAI user document; the rendered output of edh-on-aws/desktop has none."
    }
    precondition {
      # IAM counts managed-policy size without white space; jsonencode writes none.
      condition     = length(local.dsw_user_policy_json) <= 6144
      error_message = "The user policy ${local.dsw_user_policy_name} has ${length(local.dsw_user_policy_json)} characters, above the 6,144 that IAM accepts for a managed policy: shorten project_name or environment, or render fewer documents."
    }
    precondition {
      condition     = !local.dsw_owner_scope || alltrue([for p in local.dsw_owner_principal_arn_patterns : split(":", p)[4] == local.account_id])
      error_message = "desktop_owner_principal_arn_patterns must name roles of this account (${local.account_id})."
    }
  }
}

resource "aws_iam_policy" "desktop_software_read" {
  for_each = local.dsw_read_revisions

  name        = "${local.dsw_read_policy_name_base}-${each.key}"
  path        = "/${var.project_name}/"
  description = "Read-only, non-secret grants for the PAI desktop software on the desktops of EDH cluster ${var.edh_cluster_id}: the settings parameter (release floor) and the optional Isaac Sim mirror object and pai CLI source archive. Attached to EDH's desktop role in the one-time setup (bundle step OP-I3); never attached by PAI."
  policy      = local.dsw_read_policy_json
  tags        = merge(local.dsw_tags, { "pai:policy-revision" = each.key })

  lifecycle {
    # A revision never changes after creation; new content is a new revision (a new name).
    ignore_changes = [policy, description]
  }
}

# =============================================================================
# Image policy pai-<environment>-edh-<cluster_id>-desktop-image (path /<project_name>/), only with
# enable_desktop_image_documents: for the PAI maintainers who run `pai edh image bake` with their own AWS identity.
# Created unattached; the one-time setup attaches it to the image owners' permission set or role (bundle step
# OP-A1). The builder is a temporary EDH desktop of the image-bake project (site file image_bake_project, default
# pai-image-bake): EDH tags it edh:JobProject at launch, so the policy reaches those desktops only. It sends the PAI
# setup, add-on (not the per-user ones) and image documents, reads their state and logs, and creates private AMIs
# of those desktops that carry pai:protected=true and pai:stack. Never granted: AWS-RunShellScript or any other
# document, ec2:ModifyImageAttribute, ec2:DeregisterImage, instance start, stop, run or terminate (EDH does those),
# iam:PassRole and ssm:StartSession.
# =============================================================================

locals {
  dsw_image_policy_enabled = local.dsw_enabled && var.enable_desktop_image_documents
  dsw_image_policy_name    = "${local.dsw_policy_prefix}-image"
  dsw_image_policy_arn     = "arn:${local.partition}:iam::${local.account_id}:policy/${var.project_name}/${local.dsw_image_policy_name}"
  dsw_bake_project         = local.dsw_image_bake_project != "" ? local.dsw_image_bake_project : "pai-image-bake"
  # Add-ons that fill one user's own storage are never baked (`pai edh image bake` refuses them as well).
  dsw_bake_document_keys = sort([
    for key in concat(local.dsw_user_document_keys, local.dsw_image_document_keys) : key
    if contains(["setup"], key) || contains(local.dsw_image_document_keys, key) || (startswith(key, "addon-") && key != "addon-isaaclab-image")
  ])
  dsw_bake_condition = {
    StringEquals = {
      "ssm:resourceTag/edh:ClusterId"  = var.edh_cluster_id
      "ssm:resourceTag/edh:NodeType"   = "dcv_node"
      "ssm:resourceTag/edh:JobProject" = local.dsw_bake_project
    }
  }
  dsw_image_arn_pattern    = "arn:${local.partition}:ec2:${var.aws_region}::image/*"
  dsw_snapshot_arn_pattern = "arn:${local.partition}:ec2:${var.aws_region}::snapshot/*"

  dsw_image_statements = [
    {
      Sid      = "RunPaiImageDocuments"
      Effect   = "Allow"
      Action   = "ssm:SendCommand"
      Resource = [for key in local.dsw_bake_document_keys : local.dsw_document_arns[key]]
    },
    {
      Sid       = "OnlyBakeDesktopsOfThisCluster"
      Effect    = "Allow"
      Action    = "ssm:SendCommand"
      Resource  = local.dsw_desktop_instance_arn
      Condition = local.dsw_bake_condition
    },
    {
      Sid         = "NoOtherDocuments"
      Effect      = "Deny"
      Action      = "ssm:SendCommand"
      NotResource = [local.dsw_document_arn_pattern, local.dsw_any_instance_arn, local.dsw_managed_instance_arn]
    },
    {
      # No resource types for these three.
      Sid      = "ReadRunState"
      Effect   = "Allow"
      Action   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ssm:ListCommands"]
      Resource = "*"
    },
    {
      Sid      = "ReadPaiDocuments"
      Effect   = "Allow"
      Action   = ["ssm:DescribeDocument", "ssm:GetDocument"]
      Resource = local.dsw_document_arn_pattern
    },
    {
      Sid      = "ReadPaiDesktopSettings"
      Effect   = "Allow"
      Action   = "ssm:GetParameter"
      Resource = local.dsw_parameter_arn
    },
    {
      Sid      = "ReadBakeLogs"
      Effect   = "Allow"
      Action   = ["logs:DescribeLogStreams", "logs:FilterLogEvents", "logs:GetLogEvents"]
      Resource = [local.dsw_log_group_arn, "${local.dsw_log_group_arn}:*"]
    },
    {
      # Describe calls have no resource-level permissions.
      Sid      = "DescribeForTheBake"
      Effect   = "Allow"
      Action   = ["ec2:DescribeImages", "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeInstanceTypes", "ec2:DescribeInstances"]
      Resource = "*"
    },
    {
      Sid      = "ImageOfBakeDesktopsOnly"
      Effect   = "Allow"
      Action   = "ec2:CreateImage"
      Resource = local.dsw_desktop_instance_arn
      Condition = {
        StringEquals = {
          "ec2:ResourceTag/edh:ClusterId"  = var.edh_cluster_id
          "ec2:ResourceTag/edh:NodeType"   = "dcv_node"
          "ec2:ResourceTag/edh:JobProject" = local.dsw_bake_project
        }
      }
    },
    {
      Sid      = "NewImagesArePaiProtected"
      Effect   = "Allow"
      Action   = "ec2:CreateImage"
      Resource = [local.dsw_image_arn_pattern, local.dsw_snapshot_arn_pattern]
      Condition = {
        StringEquals = { "aws:RequestTag/pai:protected" = "true" }
        Null         = { "aws:RequestTag/pai:stack" = "false" }
      }
    },
    {
      Sid       = "TagsOnlyAtCreation"
      Effect    = "Allow"
      Action    = "ec2:CreateTags"
      Resource  = [local.dsw_image_arn_pattern, local.dsw_snapshot_arn_pattern]
      Condition = { StringEquals = { "ec2:CreateAction" = "CreateImage" } }
    },
    {
      # EDH's release, for the bake's compatibility check.
      Sid      = "ReadEdhRelease"
      Effect   = "Allow"
      Action   = "ssm:GetParameter"
      Resource = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:parameter/edh/${var.edh_cluster_id}/configuration/Version"
    },
  ]

  dsw_image_policy_json = jsonencode({ Version = "2012-10-17", Statement = local.dsw_image_statements })
}

resource "aws_iam_policy" "desktop_image" {
  count = local.dsw_image_policy_enabled ? 1 : 0

  name        = local.dsw_image_policy_name
  path        = "/${var.project_name}/"
  description = "PAI image bakes for EDH cluster ${var.edh_cluster_id}: run the PAI setup and image documents on desktops of the image-bake project with the caller's own identity, and create private, pai:protected AMIs of them. Attached in the one-time setup (bundle step OP-A1, image owners); never attached by PAI."
  policy      = local.dsw_image_policy_json
  tags        = local.dsw_tags

  lifecycle {
    ignore_changes = [description]

    precondition {
      condition     = contains(local.dsw_bake_document_keys, "setup") && contains(local.dsw_bake_document_keys, "image-generalize")
      error_message = "The image policy needs the setup and image-generalize documents; render them and set enable_desktop_image_documents = true."
    }
    precondition {
      condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", local.dsw_bake_project))
      error_message = "image_bake_project in the site file must be an EDH project name (letters, digits, '.', '_' and '-')."
    }
    precondition {
      condition     = length(local.dsw_image_policy_json) <= 6144
      error_message = "The image policy ${local.dsw_image_policy_name} has ${length(local.dsw_image_policy_json)} characters, above the 6,144 that IAM accepts."
    }
  }
}

output "desktop_image_policy" {
  description = "The unattached image policy for PAI maintainers (`pai edh image bake`; null unless enable_desktop_image_documents): the one-time setup attaches it to the image owners' permission set or role (bundle step OP-A1)."
  value = local.dsw_image_policy_enabled ? {
    name          = local.dsw_image_policy_name
    arn           = local.dsw_image_policy_arn
    path          = "/${var.project_name}/"
    bake_project  = local.dsw_bake_project
    documents     = local.dsw_bake_document_keys
    policy_bytes  = length(local.dsw_image_policy_json)
    policy_sha256 = sha256(local.dsw_image_policy_json)
    step_id       = "OP-A1"
  } : null
}
