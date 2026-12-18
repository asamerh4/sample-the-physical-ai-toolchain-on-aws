# =============================================================================
# Inputs of edh-on-aws/operator. They come from the PAI bundle file <prefix>-<cluster_id>.operator.tfvars.json
# (copy it to bundle.auto.tfvars.json here). Edit nothing by hand: ask the PAI administrator for a new
# bundle revision instead, so that both sides keep one source of truth.
# =============================================================================

variable "aws_region" {
  description = "AWS Region of the EDH cluster."
  type        = string
}

variable "edh_cluster_id" {
  description = "EDH cluster id."
  type        = string

  validation {
    condition     = can(regex("^edh-[A-Za-z0-9]{1,11}$", var.edh_cluster_id))
    error_message = "edh_cluster_id must be edh- followed by 1 to 11 letters or digits."
  }
}

variable "project_name" {
  description = "PAI project name: every PAI policy lives under the IAM path /<project_name>/."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.project_name))
    error_message = "project_name uses lowercase letters, digits and hyphens."
  }
}

variable "bundle_digest" {
  description = "Digest of the bundle these inputs come from; echoed as applied_bundle_digest for the PAI administrator."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.bundle_digest))
    error_message = "bundle_digest must be sha256:<64 hex characters>."
  }
}

variable "bundle_revision" {
  description = "Revision of the bundle these inputs come from."
  type        = number
  default     = null
}

variable "edh_vpc_id" {
  description = "The EDH VPC (from the bundle)."
  type        = string
  default     = null

  validation {
    condition     = var.edh_vpc_id == null ? true : can(regex("^vpc-[0-9a-f]+$", var.edh_vpc_id))
    error_message = "edh_vpc_id must be a VPC id."
  }
}

variable "pai_secondary_cidr" {
  description = "Step OP-N1: the CIDR to associate with the EDH VPC. null: not applicable (peered topology)."
  type        = string
  default     = null

  validation {
    condition = var.pai_secondary_cidr == null ? true : (
      can(cidrnetmask(var.pai_secondary_cidr)) && can(regex("^[0-9.]+/[0-9]+$", var.pai_secondary_cidr)) &&
      try(tonumber(split("/", var.pai_secondary_cidr)[1]) >= 16 && tonumber(split("/", var.pai_secondary_cidr)[1]) <= 24, false)
    )
    error_message = "pai_secondary_cidr must be an IPv4 CIDR from /16 to /24."
  }
}

variable "policy_attachments" {
  description = "Steps OP-I1 to OP-I4: PAI policies to attach to EDH roles. Only PAI policies (IAM path /<project_name>/, name pai-*) are accepted."
  type = list(object({
    step_id                = string
    role_name              = string
    policy_arn             = string
    required               = optional(bool, true)
    policy_sha256          = optional(string)
    superseded_policy_arns = optional(list(string), [])
  }))
  default = []

  validation {
    condition     = alltrue([for a in var.policy_attachments : contains(["OP-I1", "OP-I2", "OP-I3", "OP-I4"], a.step_id)])
    error_message = "policy_attachments: step_id must be OP-I1, OP-I2, OP-I3 or OP-I4."
  }

  validation {
    condition     = alltrue([for a in var.policy_attachments : can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", a.role_name))])
    error_message = "policy_attachments: role_name must be an IAM role name."
  }

  validation {
    # Never an AWS managed policy (such as AdministratorAccess) or any customer policy outside PAI's path.
    condition = alltrue(flatten([
      for a in var.policy_attachments : [
        for arn in concat([a.policy_arn], a.superseded_policy_arns) :
        can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:policy/${var.project_name}/pai-[A-Za-z0-9+=,.@_-]+$", arn))
      ]
    ]))
    error_message = "policy_attachments: every policy must be a PAI policy, arn:aws:iam::<account-id>:policy/<project_name>/pai-...; anything else is refused."
  }

  validation {
    condition = alltrue([
      for a in var.policy_attachments : alltrue([
        for b in var.policy_attachments : b.policy_arn != a.policy_arn || a.policy_sha256 == null || b.policy_sha256 == null || b.policy_sha256 == a.policy_sha256
      ])
    ])
    error_message = "policy_attachments: every entry of the same policy must carry the same policy_sha256."
  }
}

variable "attach_recommended" {
  description = "Also attach the recommended (not required) guardrail attachments, for example to EDH's desktop placement role."
  type        = bool
  default     = true
}

variable "detach_superseded" {
  description = "Revision swap of a PAI policy: apply once with false (attaches the new revision, keeps the old one); after the PAI administrator has verified the new one, apply again with true (detaches the superseded revisions)."
  type        = bool
  default     = false
}

variable "clients_prefix_list" {
  description = "Step OP-N8: entries for EDH's <cluster_id>-Clients-IP_V4 prefix list. null: not applicable."
  type = object({
    id = string
    entries = list(object({
      cidr        = string
      description = string
    }))
  })
  default = null

  validation {
    condition     = var.clients_prefix_list == null ? true : can(regex("^pl-[0-9a-f]+$", var.clients_prefix_list.id))
    error_message = "clients_prefix_list.id must be a prefix list id (pl-...)."
  }

  validation {
    # The list gates EDH's internet-facing endpoints: never 0.0.0.0/0 or a similarly wide range.
    condition = var.clients_prefix_list == null ? true : alltrue([
      for e in var.clients_prefix_list.entries :
      can(cidrnetmask(e.cidr)) && can(regex("^[0-9.]+/[0-9]+$", e.cidr)) && try(tonumber(split("/", e.cidr)[1]) >= 8, false)
    ])
    error_message = "clients_prefix_list.entries: each cidr must be an IPv4 CIDR with a prefix of /8 or longer; 0.0.0.0/0 is refused."
  }
}
