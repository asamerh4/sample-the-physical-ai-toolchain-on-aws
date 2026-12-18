# =============================================================================
# PAI desktop software through SSM Run Command: PAI-owned documents, their log group and the settings parameter.
#
# Users install the PAI software on their own EDH GPU desktops themselves, with `pai edh desktop install` (or
# `pai edh desktop create <name> --install`), which sends these SSM Command documents with the user's own AWS
# identity. EDH's user data, bootstrap hooks and run-command features are never used, and EDH keeps managing the
# GPU driver: the documents wait for EDH's bootstrap, check the driver and never install one. This file creates
# PAI-owned resources only:
#   aws_ssm_document.desktop[<key>]            <prefix>-edh-<cluster_id>-desktop-<key>: setup, addon-<name>, status,
#                                              cancel and logs (image-* only with enable_desktop_image_documents)
#   aws_ssm_document.desktop_library[0]        <prefix>-edh-<cluster_id>-desktop-runtime: the runtime library (shared
#                                              code) that the setup, add-on and image-prepare documents read with the
#                                              desktop's role (ssm:GetDocument) and check by SHA-256; nobody sends it
#   aws_cloudwatch_log_group.desktop_software  /aws/ssm/<prefix>-edh-<cluster_id>-desktop, one stream per step
#   aws_ssm_parameter.desktop_software         /<project_name>/edh/desktop-software: where the CLI and the desktops
#                                              find the documents, their versions, the release and the release floor
# desktop_software_iam.tf holds the user policy and the desktop read policy (both unattached; the one-time setup
# attaches them, bundle steps OP-A1 and OP-I3); desktop_software_variables.tf holds the inputs.
#
# Rendered documents. edh-on-aws/desktop/render.py renders the documents from the scripts, pins and catalog of that
# folder and from the adopter's site file (cluster id, pai CLI repository and commit or a private fork's source
# archive, Isaac Lab image, Isaac Sim mirror, the team's EDH settings): render them before every apply that should
# change them.
#   python3 -I edh-on-aws/desktop/render.py --site <site file>      # writes edh-on-aws/desktop/build/ (git-ignored)
# With enable_desktop_software = true (off by default) this root reads that output from desktop_documents_dir
# (default: edh-on-aws/desktop/build):
#   manifest.json            schema pai.edh.desktop-documents/1: release, cluster id, settings parameter, setup
#                            revision and, per document key, kind, revision (doc_rev) and the SHA-256 of the content
#   documents/<key>.json     the content of each document exactly as SSM receives it
# The plan stops when the output is missing, was rendered for another cluster or settings parameter, or a document
# differs from its manifest entry. The rendered files hold the cluster id and the adopter's values: never commit
# them.
#
# Versions. Every content change makes the AWS provider create a new document version and set it as the default
# version ($DEFAULT). No version_name is used: names must be unique, so a rollback to earlier content is simply the
# next version. The CLI sends $DEFAULT and finds the current versions in the settings parameter, which Terraform
# writes after the documents. Older versions stay callable by number (SSM Run Command has no condition key for the
# document version), so every document embeds its release and the desktop refuses one below the release floor of
# the settings parameter (desktop_software_min_release; by default the current release). After a release that
# fixes a document, delete the retired versions. Only the PAI deployer may change the documents or their default
# version: an out-of-band change of the default version makes the next apply fail, which `pai edh doctor --aws`
# reports before.
#
# Privilege boundary. SSM Agent runs the documents as root on desktops whose users have no sudo, so their content is
# the boundary: fixed scripts from this repository, parameters that the API, the agent and the script validate, no
# caller-chosen URL, commit, image or path, the owner read from EDH's instance tags, and no secret in the content or
# the parameters. The documents are private (no permissions block: never shared with another account). The
# preconditions below refuse a rendered document that breaks these rules before it reaches SSM.
# =============================================================================

locals {
  # dsw = desktop software. One switch for this file and desktop_software_iam.tf.
  dsw_enabled = var.enable_desktop_software

  dsw_name_prefix    = "${local.prefix}-edh-${var.edh_cluster_id}-desktop"
  dsw_parameter_name = "/${var.project_name}/edh/desktop-software"
  dsw_log_group_name = "/aws/ssm/${local.dsw_name_prefix}"
  dsw_schema         = "pai.edh.desktop-software/1"
  # The documents the CLI cannot work without.
  dsw_required_keys = ["setup", "status", "cancel", "logs"]

  dsw_tags = merge(local.common_tags, {
    Component        = "edh-desktop-software"
    "pai:managed-by" = "edh-on-aws/infra"
  })

  # --- The rendered documents (build output of edh-on-aws/desktop/render.py, see the header) ---

  dsw_documents_dir = trimsuffix(var.desktop_documents_dir != null ? var.desktop_documents_dir : "${path.module}/../desktop/build", "/")
  dsw_manifest_path = "${local.dsw_documents_dir}/manifest.json"
  dsw_manifest      = local.dsw_enabled ? try(jsondecode(file(local.dsw_manifest_path)), null) : null
  dsw_manifest_ok   = try(local.dsw_manifest.schema == "pai.edh.desktop-documents/1" && length(local.dsw_manifest.documents) > 0, false)

  # Each document is read from documents/<key>.json under the output folder, never from a path in the manifest,
  # and only for a valid key.
  dsw_rendered = local.dsw_manifest_ok ? {
    for key, info in local.dsw_manifest.documents : key => {
      content  = can(regex("^[a-z][a-z0-9-]{1,40}$", key)) ? try(file("${local.dsw_documents_dir}/documents/${key}.json"), "") : ""
      sha256   = try(tostring(info.sha256), "")
      file     = try(tostring(info.file), "")
      kind     = try(tostring(info.kind), "")
      revision = try(tostring(info.doc_rev), "")
    }
  } : {}
  dsw_rendered_mismatch = sort([
    for key, d in local.dsw_rendered : key
    if !can(regex("^[a-z][a-z0-9-]{1,40}$", key)) || d.file != "documents/${key}.json" || d.content == "" ||
    sha256(d.content) != d.sha256 || !contains(["setup", "addon", "op", "image", "library"], d.kind) || !can(regex("^[0-9a-f]{16}$", d.revision))
  ])
  # Document names come from the site file's document_prefix; they must be this root's names.
  dsw_misnamed = local.dsw_manifest_ok ? sort([
    for key, info in local.dsw_manifest.documents : key if try(tostring(info.name), "") != "${local.dsw_name_prefix}-${key}"
  ]) : []

  # The runtime library (manifest.library, kind library): its own resource, created and updated before the
  # documents that pin its SHA-256. It is never sent, so it is in no SendCommand grant.
  dsw_library_key = try(tostring(local.dsw_manifest.library), "")
  dsw_library = local.dsw_enabled && local.dsw_library_key != "" && try(local.dsw_rendered[local.dsw_library_key].kind == "library", false) ? {
    (local.dsw_library_key) = local.dsw_rendered[local.dsw_library_key]
  } : {}

  # The documents this root creates: every user document, plus the image documents for PAI maintainers on request.
  dsw_documents = local.dsw_enabled ? {
    for key, d in local.dsw_rendered : key => d if d.kind != "library" && (d.kind != "image" || var.enable_desktop_image_documents)
  } : {}
  dsw_user_document_keys  = sort([for key, d in local.dsw_documents : key if d.kind != "image"])
  dsw_image_document_keys = sort([for key, d in local.dsw_documents : key if d.kind == "image"])

  dsw_document_names = { for key in concat(keys(local.dsw_documents), keys(local.dsw_library)) : key => "${local.dsw_name_prefix}-${key}" }
  # Known at plan time, so the policies name the exact ARNs before the documents exist.
  dsw_document_arns      = { for key, name in local.dsw_document_names : key => "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:document/${name}" }
  dsw_user_document_arns = [for key in local.dsw_user_document_keys : local.dsw_document_arns[key]]
  # The runtime library, which every desktop reads with EDH's desktop role (desktop read policy).
  dsw_runtime_document_arn = length(local.dsw_library) == 0 ? null : local.dsw_document_arns[local.dsw_library_key]
  # The documents of this root and of no other cluster: cluster ids have no hyphen after "edh-", so "-desktop-"
  # directly follows the cluster id. Only the PAI deployer creates documents with this prefix (bundle step OP-A3;
  # the user policy denies it to PAI users).
  dsw_document_arn_pattern = "arn:${local.partition}:ssm:${var.aws_region}:${local.account_id}:document/${local.dsw_name_prefix}-*"

  dsw_addons         = sort([for key in local.dsw_user_document_keys : trimprefix(key, "addon-") if startswith(key, "addon-")])
  dsw_tools          = try(sort(keys(local.dsw_manifest.tools)), sort(tolist(local.dsw_manifest.tools)), [])
  dsw_setup_revision = try(tostring(local.dsw_manifest.setup_revision), "")
  dsw_pai_cli_commit = try(tostring(local.dsw_manifest.pai_cli_commit), "")

  # Site values that the manifest may carry, at its top level or under "site".
  dsw_manifest_mirror = try(tostring(local.dsw_manifest.site.isaacsim_archive_mirror_s3_uri), tostring(local.dsw_manifest.isaacsim_archive_mirror_s3_uri), null)
  # A private fork's pai CLI source archive (site file pai_cli.artifact_s3_uri).
  dsw_manifest_pai_cli_artifact = try(tostring(local.dsw_manifest.site.pai_cli_artifact_s3_uri), null)
  dsw_manifest_image            = try(tostring(local.dsw_manifest.site.isaac_lab_image_repository), tostring(local.dsw_manifest.isaac_lab_image_repository), "")
  # The EDH project of image-bake builders (site file image_bake_project); the image policy and `pai edh image bake`
  # use it.
  dsw_image_bake_project = try(tostring(local.dsw_manifest.site.image_bake_project), "")

  # --- Release and release floor ---

  dsw_release     = try(tonumber(local.dsw_manifest.release), null)
  dsw_min_release = var.desktop_software_min_release != null ? var.desktop_software_min_release : local.dsw_release

  # --- Settings parameter (read by the CLI with the user's identity and by every document on the desktop) ---

  dsw_settings = {
    schema            = local.dsw_schema
    cluster_id        = var.edh_cluster_id
    region            = var.aws_region
    release           = local.dsw_release
    min_release       = local.dsw_min_release
    setup_revision    = local.dsw_setup_revision
    pai_cli_commit    = local.dsw_pai_cli_commit
    log_group         = local.dsw_log_group_name
    scope             = local.dsw_scope
    user_policy       = local.dsw_user_policy_name
    run_command_reads = local.dsw_opts.allow_run_command_reads
    cancel_command    = local.dsw_opts.allow_cancel_command
    # pai edh doctor warns when this is false.
    other_documents_denied = local.dsw_opts.deny_non_pai_documents
    documents = merge(
      {
        for key, d in local.dsw_documents : key => {
          name     = local.dsw_document_names[key]
          version  = aws_ssm_document.desktop[key].default_version
          revision = d.revision
          kind     = d.kind
        }
      },
      # Listed for `pai edh doctor` (existence, version, SHA-256); the CLI never sends it.
      {
        for key, d in local.dsw_library : key => {
          name     = local.dsw_document_names[key]
          version  = aws_ssm_document.desktop_library[0].default_version
          revision = d.revision
          kind     = d.kind
        }
      },
    )
    addons             = local.dsw_addons
    tools              = local.dsw_tools
    image_bake_project = local.dsw_image_bake_project == "" ? null : local.dsw_image_bake_project
  }
}

# --- The rendered documents must belong to this root ---

resource "terraform_data" "desktop_documents" {
  count = local.dsw_enabled ? 1 : 0

  input = var.edh_cluster_id

  lifecycle {
    precondition {
      condition     = local.dsw_manifest_ok
      error_message = "No rendered PAI desktop documents in ${local.dsw_documents_dir} (manifest.json of schema pai.edh.desktop-documents/1). Render them first: python3 -I edh-on-aws/desktop/render.py --site <site file> [--out <folder>, then set desktop_documents_dir]. Or set enable_desktop_software = false."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || try(local.dsw_manifest.cluster_id == var.edh_cluster_id, false)
      error_message = "The documents in ${local.dsw_documents_dir} were rendered for cluster ${try(tostring(local.dsw_manifest.cluster_id), "?")}, not ${var.edh_cluster_id}: render them again with this cluster's site file."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || try(local.dsw_manifest.settings_parameter == local.dsw_parameter_name, false)
      error_message = "The documents in ${local.dsw_documents_dir} read their settings from ${try(tostring(local.dsw_manifest.settings_parameter), "?")}, but this root writes ${local.dsw_parameter_name}: set settings_parameter in the site file to ${local.dsw_parameter_name} and render again."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || length(local.dsw_rendered_mismatch) == 0
      error_message = "Rendered documents that do not match manifest.json in ${local.dsw_documents_dir}: ${join(", ", local.dsw_rendered_mismatch)} (missing, changed after rendering, or with an invalid key, kind or revision). Render again; never edit the output by hand."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || length(local.dsw_misnamed) == 0
      error_message = "The documents in ${local.dsw_documents_dir} are named for another root (${join(", ", local.dsw_misnamed)}): set document_prefix in the site file to ${local.dsw_name_prefix}- and render again."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || local.dsw_library_key == "" || length(local.dsw_library) == 1
      error_message = "manifest.json in ${local.dsw_documents_dir} names the runtime library ${local.dsw_library_key}, but no rendered document of kind library has that key. Render again."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || alltrue([for k in local.dsw_required_keys : contains(local.dsw_user_document_keys, k)])
      error_message = "The rendered output lacks ${join(", ", [for k in local.dsw_required_keys : k if !contains(local.dsw_user_document_keys, k)])}; the CLI needs ${join(", ", local.dsw_required_keys)}."
    }
    precondition {
      condition     = !local.dsw_manifest_ok || (local.dsw_release != null && try(local.dsw_release >= 1 && floor(local.dsw_release) == local.dsw_release, false))
      error_message = "manifest.json in ${local.dsw_documents_dir} carries no release (PAI_DESKTOP_RELEASE of edh-on-aws/desktop/versions.env)."
    }
    precondition {
      condition     = local.dsw_release == null || local.dsw_min_release == null || local.dsw_min_release <= local.dsw_release
      error_message = "desktop_software_min_release is above the release of the rendered documents (${local.dsw_release == null ? "unknown" : tostring(local.dsw_release)}): every desktop would refuse them."
    }
    precondition {
      condition     = local.dsw_manifest_mirror == null || local.dsw_manifest_mirror == var.isaacsim_archive_mirror_s3_uri
      error_message = "The documents were rendered with the Isaac Sim mirror \"${coalesce(local.dsw_manifest_mirror, "-")}\", but isaacsim_archive_mirror_s3_uri is \"${var.isaacsim_archive_mirror_s3_uri}\": the desktop read policy must grant the object the documents read."
    }
    precondition {
      condition     = local.dsw_manifest_pai_cli_artifact == null || local.dsw_manifest_pai_cli_artifact == var.pai_cli_artifact_s3_uri
      error_message = "The documents were rendered with the pai CLI archive \"${coalesce(local.dsw_manifest_pai_cli_artifact, "-")}\" (site file pai_cli.artifact_s3_uri), but pai_cli_artifact_s3_uri is \"${var.pai_cli_artifact_s3_uri}\": the desktop read policy must grant the object the documents read."
    }
  }
}

# --- The runtime library (shared code; read by the documents, never sent) ---

resource "aws_ssm_document" "desktop_library" {
  count = length(local.dsw_library)

  name            = local.dsw_document_names[local.dsw_library_key]
  document_type   = "Command"
  document_format = "JSON"
  target_type     = "/AWS::EC2::Instance"
  content         = local.dsw_library[local.dsw_library_key].content
  # No permissions block: private to this account, like the documents.

  tags = merge(local.dsw_tags, {
    "pai:doc-kind" = "library"
    "pai:revision" = local.dsw_library[local.dsw_library_key].revision
    "pai:release"  = local.dsw_release == null ? "unknown" : tostring(local.dsw_release)
  })

  depends_on = [terraform_data.desktop_documents]

  lifecycle {
    precondition {
      condition     = can(jsondecode(local.dsw_library[local.dsw_library_key].content)) && try(jsondecode(local.dsw_library[local.dsw_library_key].content).schemaVersion == "2.2", false) && length(try(jsondecode(local.dsw_library[local.dsw_library_key].content).parameters, {})) == 0
      error_message = "The runtime library is not a Command document of schema 2.2 without parameters."
    }
    precondition {
      condition     = length(base64encode(local.dsw_library[local.dsw_library_key].content)) <= 81920 && !strcontains(local.dsw_library[local.dsw_library_key].content, "{{") && !strcontains(local.dsw_library[local.dsw_library_key].content, "@@")
      error_message = "The runtime library is larger than 61,440 bytes or contains {{ or @@: split it (edh-on-aws/desktop/render.py)."
    }
    precondition {
      condition = try(alltrue([
        for st in jsondecode(local.dsw_library[local.dsw_library_key].content).mainSteps :
        st.action == "aws:runShellScript" && jsonencode(st.precondition) == jsonencode({ StringEquals = ["platformType", "Linux"] }) && try(st.inputs.runCommand[0], "") == "exit 0"
      ]), false)
      error_message = "The runtime library must be one aws:runShellScript step for Linux whose command is exit 0 (it is read, never run)."
    }
    precondition {
      condition     = strcontains(try(tostring(jsondecode(local.dsw_library[local.dsw_library_key].content).description), ""), local.dsw_library[local.dsw_library_key].revision)
      error_message = "The runtime library's description must carry its revision ${local.dsw_library[local.dsw_library_key].revision} from manifest.json."
    }
  }
}

# --- The documents ---

resource "aws_ssm_document" "desktop" {
  for_each = local.dsw_documents

  name            = local.dsw_document_names[each.key]
  document_type   = "Command"
  document_format = "JSON"
  target_type     = "/AWS::EC2::Instance"
  content         = each.value.content
  # No permissions block: the documents stay private to this account. No version_name (see the header).

  tags = merge(local.dsw_tags, {
    "pai:doc-kind" = each.value.kind
    "pai:revision" = each.value.revision
    "pai:release"  = local.dsw_release == null ? "unknown" : tostring(local.dsw_release)
  })

  # The checks of the rendered output come first; the runtime library is updated before the documents that pin it.
  depends_on = [terraform_data.desktop_documents, aws_ssm_document.desktop_library]

  lifecycle {
    precondition {
      condition     = can(regex("^[a-zA-Z0-9_.-]{3,128}$", local.dsw_document_names[each.key])) && !can(regex("^(?i)(aws|amazon|amzn)", local.dsw_document_names[each.key]))
      error_message = "SSM document name ${local.dsw_document_names[each.key]} breaks the SSM naming rules (3 to 128 letters, digits, _ . -, not starting with aws, amazon or amzn): choose another project_name."
    }
    precondition {
      condition     = can(jsondecode(each.value.content)) && try(jsondecode(each.value.content).schemaVersion == "2.2", false)
      error_message = "Desktop document ${each.key} is not a Command document of schema 2.2 in JSON."
    }
    precondition {
      # 61,440 bytes (60 KiB): SSM accepts 64 KB per document, this keeps headroom. base64 measures bytes, not characters.
      condition     = length(base64encode(each.value.content)) <= 81920
      error_message = "Desktop document ${each.key} is larger than 61,440 bytes. Move a stage into a document of its own (edh-on-aws/desktop/catalog.json)."
    }
    precondition {
      # Raw {{ }} substitution would put caller input into the scripts; @@ marks an unreplaced render placeholder.
      condition     = !strcontains(each.value.content, "{{") && !strcontains(each.value.content, "@@")
      error_message = "Desktop document ${each.key} contains {{ or @@: the scripts may not use SSM parameter substitution or leave a render placeholder."
    }
    precondition {
      condition = try(alltrue([
        for s in jsondecode(each.value.content).mainSteps :
        s.action == "aws:runShellScript" && jsonencode(s.precondition) == jsonencode({ StringEquals = ["platformType", "Linux"] })
      ]), false)
      error_message = "Desktop document ${each.key}: every step must be aws:runShellScript with the precondition platformType = Linux."
    }
    precondition {
      # Every parameter reaches the script as an environment variable, validated by an anchored pattern or a value list.
      condition = try(alltrue([
        for name, p in try(jsondecode(each.value.content).parameters, {}) :
        p.type == "String" && try(p.interpolationType, "") == "ENV_VAR" && (
          can(regex("^\\^.*\\$$", try(p.allowedPattern, ""))) || length(try(p.allowedValues, [])) > 0
        )
      ]), false)
      error_message = "Desktop document ${each.key}: every parameter must be a String with interpolationType ENV_VAR and an anchored allowedPattern (^...$) or allowedValues."
    }
    precondition {
      condition     = each.value.kind == "image" || !contains(keys(try(jsondecode(each.value.content).parameters, {})), "AllowReboot")
      error_message = "Desktop document ${each.key}: user documents never take AllowReboot; only the image documents may reboot."
    }
    precondition {
      # Tracing would copy every expanded command line into the output that PAI users and the log group can read.
      condition = !can(regex("(?m)^[ \t]*set[ \t]+(-[A-Za-z]*x|-o[ \t]+xtrace)|BASH_XTRACEFD", join("\n", flatten([
        for s in try(jsondecode(each.value.content).mainSteps, []) : try(s.inputs.runCommand, [])
      ]))))
      error_message = "Desktop document ${each.key} turns on shell tracing (set -x, set -o xtrace or BASH_XTRACEFD)."
    }
    precondition {
      condition     = strcontains(try(tostring(jsondecode(each.value.content).description), ""), each.value.revision)
      error_message = "Desktop document ${each.key}: the description must carry the document revision ${each.value.revision} from manifest.json."
    }
  }
}

# --- Log group for the documents' output (SSM's CloudWatch output, one stream per step) ---

resource "aws_cloudwatch_log_group" "desktop_software" {
  count = local.dsw_enabled ? 1 : 0

  # The /aws/ssm/ prefix keeps AWS's documented node policy pattern (log-group:/aws/ssm/*) valid for adopters who
  # use it on their desktop roles.
  name              = local.dsw_log_group_name
  retention_in_days = var.desktop_software_log_retention_days
  kms_key_id        = var.desktop_software_log_kms_key_arn
  tags              = local.dsw_tags
}

# --- Settings parameter: written after the documents and the log group ---

resource "aws_ssm_parameter" "desktop_software" {
  count = local.dsw_enabled ? 1 : 0

  name        = local.dsw_parameter_name
  description = "PAI desktop software (edh-on-aws/infra): document names and versions, release and release floor, log group. Not secret: every PAI user and every desktop reads it."
  type        = "String"
  tier        = "Standard"
  # Not secret (see the description), so plans show the value for review.
  insecure_value = jsonencode(local.dsw_settings)
  tags           = local.dsw_tags

  # The release floor reaches desktops only after the documents that carry the new release exist.
  depends_on = [aws_ssm_document.desktop, aws_ssm_document.desktop_library, aws_cloudwatch_log_group.desktop_software]

  lifecycle {
    precondition {
      condition     = length(jsonencode(local.dsw_settings)) <= 4096
      error_message = "The settings parameter ${local.dsw_parameter_name} would exceed 4 KB (Standard tier)."
    }
  }
}

# --- Warnings (never block plan or apply) ---

check "desktop_software_other_documents_denied" {
  assert {
    condition     = !local.dsw_enabled || local.dsw_opts.deny_non_pai_documents
    error_message = "desktop_user_policy_options.deny_non_pai_documents is false: a PAI user whose permissions allow ssm:SendCommand with any other document (AWS-RunShellScript included) can then run it as root on every desktop that the user policy reaches. Keep it true unless the principal that carries the user policy holds no other SendCommand grant."
  }
}

check "desktop_software_isaac_lab_image_pull" {
  assert {
    condition     = !local.dsw_enabled || local.dsw_manifest_image == "" || var.enable_desktop_containers
    error_message = "The documents install an Isaac Lab image (isaaclab-image add-on), but enable_desktop_containers is false: the add-on pulls through EDH's desktop role, which needs the read-only ECR policy. Set enable_desktop_containers = true and apply bundle step OP-I3, or render without the image."
  }
}

check "desktop_software_release_floor" {
  assert {
    condition     = !local.dsw_enabled || local.dsw_release == null || local.dsw_min_release == local.dsw_release
    error_message = "desktop_software_min_release (${local.dsw_min_release == null ? "unknown" : tostring(local.dsw_min_release)}) is below the current release (${local.dsw_release == null ? "unknown" : tostring(local.dsw_release)}): desktops still accept the older document versions down to that release. Raise it to the current release once desktops may use the new documents, then delete the retired versions."
  }
}

# --- Outputs ---

output "desktop_software" {
  description = "The PAI desktop software (null unless enable_desktop_software): documents, log group, settings parameter and the unattached policies that the one-time setup attaches (user policy: bundle step OP-A1; desktop read policy: bundle step OP-I3)."
  value = local.dsw_enabled ? {
    release            = local.dsw_release
    min_release        = local.dsw_min_release
    setup_revision     = local.dsw_setup_revision
    pai_cli_commit     = local.dsw_pai_cli_commit
    scope              = local.dsw_scope
    documents_dir      = local.dsw_documents_dir
    settings_parameter = { name = local.dsw_parameter_name, arn = local.dsw_parameter_arn }
    log_group          = { name = local.dsw_log_group_name, arn = local.dsw_log_group_arn }
    documents = {
      for key, d in local.dsw_documents : key => {
        name            = local.dsw_document_names[key]
        arn             = local.dsw_document_arns[key]
        kind            = d.kind
        revision        = d.revision
        default_version = aws_ssm_document.desktop[key].default_version
        latest_version  = aws_ssm_document.desktop[key].latest_version
      }
    }
    runtime_library = length(local.dsw_library) == 0 ? null : {
      name            = local.dsw_document_names[local.dsw_library_key]
      arn             = local.dsw_runtime_document_arn
      revision        = local.dsw_library[local.dsw_library_key].revision
      default_version = aws_ssm_document.desktop_library[0].default_version
    }
    user_policy = {
      name         = local.dsw_user_policy_name
      arn          = local.dsw_user_policy_arn
      path         = "/${var.project_name}/"
      policy_bytes = length(local.dsw_user_policy_json)
      step_id      = "OP-A1"
    }
    read_policy = {
      name                   = local.dsw_read_policy_name
      arn                    = local.dsw_read_policy_arn
      revision               = local.dsw_read_policy_revision
      policy_sha256          = sha256(local.dsw_read_policy_json)
      superseded_policy_arns = local.dsw_read_superseded_policy_arns
      attach_to_role         = local.edh_vdi_role_name
      step_id                = "OP-I3"
    }
  } : null
}

output "desktop_software_policy_documents" {
  description = "The user policy, the desktop read policy and (with enable_desktop_image_documents) the image policy documents, for review before the one-time setup attaches them (null unless enable_desktop_software)."
  value = local.dsw_enabled ? {
    user  = local.dsw_user_policy_json
    read  = local.dsw_read_policy_json
    image = local.dsw_image_policy_enabled ? local.dsw_image_policy_json : null
  } : null
}
