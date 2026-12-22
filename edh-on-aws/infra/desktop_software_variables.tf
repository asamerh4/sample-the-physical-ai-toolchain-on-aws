# =============================================================================
# Inputs of the PAI desktop software (desktop_software.tf, desktop_software_iam.tf): the PAI-owned SSM Command
# documents that users run on their own EDH GPU desktops with SSM Run Command, their log group, the settings
# parameter /<project_name>/edh/desktop-software, and the unattached user and desktop read policies.
#
# Every input is an adoption parameter. No default describes an account, Region, cluster, directory or user: the
# defaults are product choices (scopes, switches, retention) or empty.
#
# The values that go into the documents themselves (the pai CLI repository and commit, the Isaac Lab image, the
# Isaac Sim mirror, the team's non-secret EDH settings, the subordinate ID layout) belong to the adopter's site
# file of edh-on-aws/desktop/render.py, which validates them and renders them into the documents; they are never
# document parameters, so a caller can never choose a URL, commit, image or path. This root checks that the
# rendered output belongs to it (cluster id, settings parameter) and needs only the mirror's location, for the
# desktop read policy. Nothing here is a secret: the documents and the settings parameter are readable by every PAI
# user and every desktop account.
#
# Shared inputs of this root that the desktop software also uses (declared in variables.tf): aws_region,
# project_name, environment, edh_cluster_id and enable_desktop_containers.
# =============================================================================

# --- Switches and scope ---

variable "enable_desktop_software" {
  description = "Create the PAI desktop software: the SSM Command documents (setup, add-ons, status, cancel, logs), their log group, the settings parameter /<project_name>/edh/desktop-software, the user policy and the desktop read policy. The policies are created unattached; the one-time setup attaches them (bundle steps OP-A1 and OP-I3). Set it to true in the one-time setup, after rendering the documents into desktop_documents_dir (python3 -I edh-on-aws/desktop/render.py --site <site file>); the plan then refuses missing or foreign output. Off by default, because the documents are rendered before Terraform runs: until then this root plans without them."
  type        = bool
  default     = false
}

variable "desktop_documents_dir" {
  description = "Folder with the rendered documents (manifest.json and documents/<key>.json), the output of edh-on-aws/desktop/render.py. null (default): edh-on-aws/desktop/build, the renderer's default output. Render into a folder per cluster (render.py --out) when one checkout serves several clusters; the plan refuses output rendered for another cluster."
  type        = string
  default     = null

  validation {
    condition     = var.desktop_documents_dir == null ? true : length(trimspace(var.desktop_documents_dir)) > 0
    error_message = "desktop_documents_dir must be a folder path, or null for edh-on-aws/desktop/build."
  }
}

variable "desktop_software_scope" {
  description = <<-EOT
    Which desktops the user policy lets a PAI user run the PAI documents on:
      owner    only the caller's own desktops: EDH's edh:JobOwner tag must equal the caller's principal tag
               desktop_owner_principal_tag, and the caller must be a principal of desktop_owner_principal_arn_patterns
               (fails closed when the tag is missing). Recommended wherever IAM Identity Center (or the identity
               provider's SAML session tags) passes the EDH user name from an attribute that only admins manage.
      cluster  every desktop of this EDH cluster. The documents are fixed and run no caller-chosen code, so another
               user can disrupt (repair, cancel, fill the disk) but not gain rights. For trusted teams only.
    null (default): owner when desktop_owner_principal_tag is set, otherwise cluster.
  EOT
  type        = string
  default     = null

  validation {
    condition     = var.desktop_software_scope == null ? true : contains(["owner", "cluster"], var.desktop_software_scope)
    error_message = "desktop_software_scope must be \"owner\", \"cluster\" or null (owner when desktop_owner_principal_tag is set)."
  }

  validation {
    condition     = var.desktop_software_scope != "owner" || var.desktop_owner_principal_tag != ""
    error_message = "desktop_software_scope = \"owner\" needs desktop_owner_principal_tag: the key of the principal tag that carries the caller's EDH user name (an IAM Identity Center attribute for access control, bundle step OP-A4)."
  }
}

variable "desktop_owner_principal_tag" {
  description = "Key of the principal (session) tag whose value equals the caller's EDH user name, for the owner scope: for example the key of an IAM Identity Center attribute for access control that the account admin maps from an admin-managed source such as the user name, never from a profile field users can edit (bundle step OP-A4). Values are compared case-sensitively with EDH's lowercase user names. Empty (default): no owner scope."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^([A-Za-z0-9_.:/=+@-]{1,128})?$", var.desktop_owner_principal_tag)) && !startswith(lower(var.desktop_owner_principal_tag), "aws:")
    error_message = "desktop_owner_principal_tag must be a tag key of 1 to 128 letters, digits and _ . : / = + @ - that does not start with aws: (or empty)."
  }
}

variable "desktop_owner_principal_arn_patterns" {
  description = "Owner scope only: the principals that may use the owner-scoped grant, as IAM role ARN patterns of this account (aws:PrincipalArn, which is the role ARN for a role session). The tag that names the owner is trusted only from these principals. null (default): the roles that IAM Identity Center creates in this account (role/aws-reserved/sso.amazonaws.com/*). Without Identity Center, list the roles of your identity provider's federation; no role listed here may let other principals assume it with session tags of their choice (sts:TagSession)."
  type        = list(string)
  default     = null

  validation {
    condition = var.desktop_owner_principal_arn_patterns == null ? true : (
      length(var.desktop_owner_principal_arn_patterns) >= 1 && length(var.desktop_owner_principal_arn_patterns) <= 10 &&
      alltrue([for p in var.desktop_owner_principal_arn_patterns :
        can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/*?-]{1,512}$", p)) &&
        !can(regex(":role/[*?/]*$", p))
      ])
    )
    error_message = "desktop_owner_principal_arn_patterns must list 1 to 10 IAM role ARN patterns (arn:aws:iam::<account-id>:role/<path>/<name>, wildcards * and ? allowed), none of them matching every role of the account (role/*)."
  }
}

variable "desktop_user_policy_options" {
  description = <<-EOT
    Statements of the user policy <prefix>-edh-<cluster_id>-desktop-user:
      deny_non_pai_documents         (true)  deny ssm:SendCommand with any other document, S3 output included, so an
                                             SSM grant elsewhere in the caller's permissions (AWS-RunShellScript
                                             for another purpose) can never reach the desktops through this policy's
                                             instance grant. Turn off only for a principal that holds no other
                                             SendCommand grant.
      deny_start_session             (true)  deny Session Manager and EC2 Instance Connect on every node of this EDH
                                             cluster (Session Manager's ssm-user gets passwordless sudo)
      deny_edh_tag_changes           (true)  deny creating or deleting edh:* tags anywhere (nobody re-tags an
                                             instance into scope or to another owner)
      deny_desktop_software_changes  (true)  deny changing, re-sharing or deleting the PAI documents, the settings
                                             parameter and the log group (only the PAI deployer changes them). Do not
                                             attach this policy to the principal that applies edh-on-aws/infra.
      allow_run_command_reads        (true)  ssm:ListCommands, ListCommandInvocations and GetCommandInvocation. They
                                             have no resource types: holders can read every Run Command's
                                             parameters and output in the account and Region. Set to false where any
                                             workload passes secrets through Run Command; the CLI then follows runs
                                             through the PAI log group only.
      allow_cancel_command           (false) ssm:CancelCommand on "*" (no resource types): it could cancel any
                                             command in the account and Region. The cancel document stops PAI jobs
                                             without it.
      via_aws_service_companion      (false) owner scope: a companion allow on the PAI documents for requests that
                                             AWS services make on the caller's behalf (aws:ViaAWSService), which AWS
                                             asks for when a SendCommand policy uses global condition keys. Never on
                                             instances. Turn on only if owner-scoped sends fail with it off.
  EOT
  type = object({
    deny_non_pai_documents        = optional(bool, true)
    deny_start_session            = optional(bool, true)
    deny_edh_tag_changes          = optional(bool, true)
    deny_desktop_software_changes = optional(bool, true)
    allow_run_command_reads       = optional(bool, true)
    allow_cancel_command          = optional(bool, false)
    via_aws_service_companion     = optional(bool, false)
  })
  default  = {}
  nullable = false
}

variable "enable_desktop_image_documents" {
  description = "Also create the image documents (image-prepare, image-generalize) for PAI maintainers who bake desktop images. No user policy ever grants them; they are sent with a maintainer's own rights. Off by default: baked images are an optional speed-up."
  type        = bool
  default     = false
}

# --- Release floor ---

variable "desktop_software_min_release" {
  description = "Release floor of the documents (an integer). Every document version embeds the PAI desktop release it was rendered from (PAI_DESKTOP_RELEASE in edh-on-aws/desktop/versions.env), and the desktop refuses a document whose release is below this floor, read from the settings parameter. Old document versions stay callable by number, so keep the floor at the current release (null, the default) and raise it with every release that fixes a flaw in a document; then delete the retired versions (aws ssm delete-document --name <document> --document-version <n>)."
  type        = number
  default     = null

  validation {
    condition     = var.desktop_software_min_release == null ? true : (var.desktop_software_min_release >= 1 && floor(var.desktop_software_min_release) == var.desktop_software_min_release)
    error_message = "desktop_software_min_release must be a whole number of at least 1, or null for the current release."
  }
}

# --- Logs ---

variable "desktop_software_log_retention_days" {
  description = "Retention of the documents' log group /aws/ssm/<prefix>-edh-<cluster_id>-desktop, in days (one of the values CloudWatch Logs accepts; 0 keeps the logs forever)."
  type        = number
  default     = 90

  validation {
    condition     = contains([0, 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.desktop_software_log_retention_days)
    error_message = "desktop_software_log_retention_days must be a value CloudWatch Logs accepts: 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653 (or 0 for no expiry)."
  }
}

variable "desktop_software_log_kms_key_arn" {
  description = "Optional customer managed KMS key for the documents' log group (key ARN in aws_region). Its key policy must allow CloudWatch Logs in this Region to use the key. null (default): CloudWatch Logs' own encryption."
  type        = string
  default     = null

  validation {
    condition = var.desktop_software_log_kms_key_arn == null ? true : (
      can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/(mrk-)?[0-9a-f-]{32,36}$", var.desktop_software_log_kms_key_arn)) &&
      split(":", var.desktop_software_log_kms_key_arn)[3] == var.aws_region
    )
    error_message = "desktop_software_log_kms_key_arn must be the ARN of a KMS key in aws_region (arn:aws:kms:<region>:<account-id>:key/<key-id>); aliases are not accepted."
  }
}

# --- Desktop read policy (EDH's shared desktop role, bundle step OP-I3) ---

variable "desktop_read_describe_log_groups" {
  description = "Add logs:DescribeLogGroups (no resource types, so on \"*\") to the desktop read policy. AWS lists it for nodes that send Run Command output to CloudWatch Logs, and EDH's desktop role lacks it; add it only if the documents' output does not reach the PAI log group without it. It lets every desktop account list the log group names of the Region."
  type        = bool
  default     = false
}

variable "retained_desktop_read_revisions" {
  description = "Older revisions of the desktop read policy (the 8-character suffix of <prefix>-edh-<cluster_id>-desktop-read-<revision>) to keep while EDH's desktop role still carries them. A content change creates a new revision; list the previous one here, attach the new one and detach the old one (bundle step OP-I3 once more), then remove it from this list."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for r in var.retained_desktop_read_revisions : can(regex("^[0-9a-f]{8}$", r))])
    error_message = "retained_desktop_read_revisions entries are 8 lowercase hex characters (the suffix of the policy name)."
  }
}

# --- The site values this root needs (the objects the desktop read policy grants) ---

variable "isaacsim_archive_mirror_s3_uri" {
  description = "The Isaac Sim mirror of the site file (isaacsim_archive_mirror_s3_uri), if the adopter uses one: a copy of the Isaac Sim standalone archive in an S3 bucket the adopter owns (s3://<bucket>/<key>), which the isaacsim stage downloads instead of the vendor URL. The desktop read policy lets EDH's desktop role read exactly this object (bundle step OP-I3); the pinned SHA-256 still decides what is installed. Use SSE-S3 or the AWS managed key: the policy never grants kms:Decrypt. Empty (default): no mirror."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^(s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](/[A-Za-z0-9._-]+){1,40})?$", var.isaacsim_archive_mirror_s3_uri)) && length(var.isaacsim_archive_mirror_s3_uri) <= 1024
    error_message = "isaacsim_archive_mirror_s3_uri must be s3://<bucket>/<key> (letters, digits and . _ - in each key segment, no empty segments, as the site file requires), or empty."
  }
}

variable "pai_cli_artifact_s3_uri" {
  description = "For a private fork of PAI: the site file's pai_cli.artifact_s3_uri, the source archive of the pinned commit (git archive, made in the team's CI) in an S3 bucket the adopter owns (s3://<bucket>/<key>), which the pai stage reads instead of fetching the repository. The desktop read policy lets EDH's desktop role read exactly this object (bundle step OP-I3); the site file's pai_cli.artifact_sha256 and the commit id that git archive records in the archive decide what is installed. Use SSE-S3 or the AWS managed key: the policy never grants kms:Decrypt. Empty (default): the stage fetches the public repository."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^(s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](/[A-Za-z0-9._-]+){1,40})?$", var.pai_cli_artifact_s3_uri)) && length(var.pai_cli_artifact_s3_uri) <= 1024
    error_message = "pai_cli_artifact_s3_uri must be s3://<bucket>/<key> (letters, digits and . _ - in each key segment, no empty segments, as the site file requires), or empty."
  }
}
