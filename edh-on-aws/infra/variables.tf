# =============================================================================
# Inputs of edh-on-aws/infra. Only four are required: aws_region, edh_cluster_id, desktop_budget_limit_usd
# and, in the default edh_vpc topology, pai_secondary_cidr. See terraform.tfvars.example.
# The Batch front-door inputs are declared in batch_front_door_variables.tf.
# =============================================================================

# --- Identity of the deployment ---

variable "aws_region" {
  description = "AWS Region of the EDH cluster (/edh/<edh_cluster_id>/configuration/Region). PAI and EDH must run in the same account and Region. There is no default: nothing is assumed about the Region."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be the name of the EDH cluster's AWS Region (<area>-<location>-<number>), as /edh/<edh_cluster_id>/configuration/Region shows it."
  }
}

variable "project_name" {
  description = "PAI project name. Must match the Foundation (foundation/infra)."
  type        = string
  default     = "physical-ai"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.project_name))
    error_message = "project_name uses lowercase letters, digits and hyphens (2 to 31 characters), starting with a letter."
  }

  validation {
    condition     = var.project_name != "edh"
    error_message = "project_name must not be \"edh\": /edh/ in SSM Parameter Store belongs to EDH clusters."
  }
}

variable "environment" {
  description = "PAI environment name (dev, staging, prod). Must match the Foundation."
  type        = string
  default     = "dev"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,15}$", var.environment))
    error_message = "environment uses lowercase letters, digits and hyphens (1 to 16 characters), starting with a letter."
  }
}

variable "edh_cluster_id" {
  description = "Id of the existing EDH cluster (edh- followed by up to 11 letters or digits, as the EDH installer requires). Discovery reads /edh/<edh_cluster_id>/ in SSM Parameter Store."
  type        = string

  validation {
    condition     = can(regex("^edh-[A-Za-z0-9]{1,11}$", var.edh_cluster_id))
    error_message = "edh_cluster_id must be edh- followed by 1 to 11 letters or digits (the EDH installer's cluster-name rule)."
  }
}

# --- Network ---

variable "edh_topology" {
  description = "edh_vpc (default): PAI runs in private PAI subnets inside the EDH VPC, in a secondary CIDR that the one-time setup associates (bundle step OP-N1). peered: PAI keeps the Foundation's own VPC and requests a VPC peering connection that the one-time setup accepts (steps OP-P1 and OP-P2)."
  type        = string
  default     = "edh_vpc"

  validation {
    condition     = contains(["edh_vpc", "peered"], var.edh_topology)
    error_message = "edh_topology must be \"edh_vpc\" or \"peered\"."
  }
}

variable "pai_secondary_cidr" {
  description = "IPv4 CIDR (a /16 to /24) for the PAI subnets in the EDH VPC. Required for edh_vpc. It must not overlap any CIDR of the EDH VPC or any network PAI must reach (see additional_blocked_cidrs). The one-time setup associates it after the EDH install (step OP-N1), so EDH's security groups, which trust only the CIDRs known at install time, do not trust PAI hosts."
  type        = string
  default     = null

  validation {
    condition = var.pai_secondary_cidr == null ? true : (
      can(cidrnetmask(var.pai_secondary_cidr)) &&
      can(regex("^[0-9.]+/[0-9]+$", var.pai_secondary_cidr)) &&
      try(tonumber(split("/", var.pai_secondary_cidr)[1]) >= 16 && tonumber(split("/", var.pai_secondary_cidr)[1]) <= 24, false) &&
      try(cidrhost(var.pai_secondary_cidr, 0) == split("/", var.pai_secondary_cidr)[0], false)
    )
    error_message = "pai_secondary_cidr must be an IPv4 network address with a prefix from /16 to /24 and zero host bits (<network address>/<16 to 24>), in a range you choose that overlaps no CIDR of the EDH VPC and no network PAI must reach."
  }
}

variable "pai_subnet_newbits" {
  description = "Bits added to the secondary CIDR's prefix for each PAI subnet: 4 turns a /16 into one /20 per Availability Zone. 2 to the power of this value must be at least the number of EDH Availability Zones."
  type        = number
  default     = 4

  validation {
    condition     = var.pai_subnet_newbits >= 1 && var.pai_subnet_newbits <= 8 && floor(var.pai_subnet_newbits) == var.pai_subnet_newbits
    error_message = "pai_subnet_newbits must be a whole number from 1 to 8."
  }
}

variable "additional_blocked_cidrs" {
  description = "Extra IPv4 CIDRs the PAI secondary CIDR must not overlap: planned peers, the OSMO VPC, on-premises ranges. Always blocked as well: 10.0.0.0/16 (EDH installer and OSMO default), 10.1.0.0/16 (Foundation default) and 100.64.0.0/16 (EDH's mesh overlay)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.additional_blocked_cidrs : can(cidrnetmask(c))])
    error_message = "additional_blocked_cidrs entries must be IPv4 CIDRs."
  }
}

variable "acknowledge_edh_vpc_lifecycle" {
  description = "Set to true when the EDH installer created the VPC (its Name tag is <cluster_id>-VPC). PAI subnets then live in a VPC that EDH's uninstaller manages: remove PAI (terraform destroy here) before EDH is uninstalled, and never run EDH's plain uninstaller while PAI is deployed. PAI creates no subnet in such a VPC until this is true."
  type        = bool
  default     = false
}

variable "request_s3_gateway_endpoint" {
  description = "Render bundle step OP-N4: an S3 gateway endpoint on the PAI route tables, so training data does not flow through the NAT gateway (it saves NAT data charges). The one-time setup creates it, or adds the PAI route tables to existing_s3_gateway_endpoint_id."
  type        = bool
  default     = true
}

variable "existing_s3_gateway_endpoint_id" {
  description = "An S3 gateway endpoint that already exists in the EDH VPC. OP-N4 then adds the PAI route tables to it instead of creating a new endpoint."
  type        = string
  default     = null

  validation {
    condition     = var.existing_s3_gateway_endpoint_id == null ? true : can(regex("^vpce-[0-9a-f]+$", var.existing_s3_gateway_endpoint_id))
    error_message = "existing_s3_gateway_endpoint_id must be a VPC endpoint id (vpce-...)."
  }
}

variable "edh_clients_prefix_list_entries" {
  description = "Client CIDRs that the one-time setup adds to EDH's <cluster_id>-Clients-IP_V4 prefix list (bundle step OP-N8), for machine clients of the EDH portal that are outside the users' allowed networks. Never 0.0.0.0/0: the list gates EDH's internet-facing endpoints."
  type = list(object({
    cidr        = string
    description = string
  }))
  default = []

  validation {
    condition = alltrue([
      for e in var.edh_clients_prefix_list_entries :
      can(cidrnetmask(e.cidr)) && can(regex("^[0-9.]+/[0-9]+$", e.cidr)) && try(tonumber(split("/", e.cidr)[1]) >= 8, false)
    ])
    error_message = "edh_clients_prefix_list_entries: each cidr must be an IPv4 CIDR with a prefix of /8 or longer; 0.0.0.0/0 and other very wide ranges are refused."
  }

  validation {
    condition     = alltrue([for e in var.edh_clients_prefix_list_entries : length(e.description) > 0 && length(e.description) <= 255])
    error_message = "edh_clients_prefix_list_entries: each entry needs a description of 1 to 255 characters (who or what the client is)."
  }
}

variable "vpc_bpa_subnet_exclusions" {
  description = <<-EOT
    Rendered into bundle step OP-N10 of the one-time setup. When VPC Block Public Access blocks ingress in the account
    and Region, internet-facing endpoints in the EDH VPC are unreachable until their public subnets are excluded.
    Map of EDH public subnet id => exclusion mode, only for the subnets you choose to expose:
      allow-bidirectional  internet-facing load balancers (EDH portal and DCV gateway)
      allow-egress         the subnet of a NAT gateway, needed only in block-bidirectional mode
    Prefer private access (VPN or Session Manager) where possible. PAI subnets are private and never need an exclusion.
  EOT
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k, v in var.vpc_bpa_subnet_exclusions : can(regex("^subnet-[0-9a-f]+$", k)) && contains(["allow-bidirectional", "allow-egress"], v)])
    error_message = "vpc_bpa_subnet_exclusions maps subnet ids (subnet-...) to \"allow-bidirectional\" or \"allow-egress\"."
  }
}

# --- Guardrail (bundle step OP-I1) ---

variable "guardrail_extra_role_names" {
  description = "Further EDH roles that should carry the guardrail, besides the controller role that is always included: for example the roles of EDH Lambda functions that can terminate instances, cancel capacity reservations or deregister images account-wide (such as EDH's Spot interruption capture function <cluster_id>-SpotInterruptionCapture). The runbook shows how to find them."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for n in var.guardrail_extra_role_names : can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", n))])
    error_message = "guardrail_extra_role_names entries must be IAM role names (not ARNs)."
  }
}

variable "retained_guardrail_revisions" {
  description = "Older guardrail revisions (the 8-character suffix of the policy name) to keep while an EDH role still carries them. A content change creates a new revision; list the previous one here, attach the new one and detach the old one (bundle step OP-I1 once more), then remove it from this list."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for r in var.retained_guardrail_revisions : can(regex("^[0-9a-f]{8}$", r))])
    error_message = "retained_guardrail_revisions entries are 8 lowercase hex characters (the suffix of pai-edh-guardrail-<prefix>-<revision>)."
  }
}

variable "release_pai_network" {
  description = "Publish the PAI subnets for the Foundation (/<project_name>/edh/network-release) once they exist and the guardrail is attached to EDH's controller role. Set to false to hold PAI compute out of the EDH VPC regardless."
  type        = bool
  default     = true
}

# --- Capacity reservations for the "reserved" desktop option ---

variable "capacity_reservations" {
  description = <<-EOT
    Optional On-Demand Capacity Reservations for "reserved" desktops (none by default), keyed by a short name. Each is
    created targeted and tagged pai:protected=true and pai:capacity-use=edh-desktops, so the guardrail lets EDH launch
    desktops into it but never cancel, modify or re-tag it. A reservation is billed around the clock, used or not.
    Each needs an EDH private subnet in its Availability Zone. Example:
      capacity_reservations = {
        desktops = { instance_type = "g6e.4xlarge", availability_zone = "<az>", instance_count = 2,
                     end_date = "<YYYY-MM-DDThh:mm:ssZ>" }
      }
  EOT
  type = map(object({
    instance_type     = string
    availability_zone = string
    instance_count    = optional(number, 1)
    end_date          = optional(string)
    instance_platform = optional(string, "Linux/UNIX")
  }))
  default = {}

  validation {
    condition     = alltrue([for k in keys(var.capacity_reservations) : can(regex("^[a-z0-9][a-z0-9-]{0,30}$", k))])
    error_message = "capacity_reservations keys use lowercase letters, digits and hyphens (at most 31 characters)."
  }

  validation {
    condition = alltrue([
      for r in values(var.capacity_reservations) :
      can(regex("^[a-z0-9-]+\\.[a-z0-9]+$", r.instance_type)) && !strcontains(r.instance_type, "metal") &&
      r.instance_count >= 1 && r.instance_count <= 20 && floor(r.instance_count) == r.instance_count &&
      can(regex("^[a-z]{2}(-[a-z]+)+-[0-9][a-z]$", r.availability_zone))
    ])
    error_message = "capacity_reservations: instance_type must be an exact, non-metal EC2 size (for example g6e.4xlarge), instance_count 1 to 20, availability_zone the name of an Availability Zone of the EDH cluster's Region (<region> followed by a letter)."
  }

  validation {
    condition     = alltrue([for r in values(var.capacity_reservations) : r.end_date == null ? true : can(formatdate("YYYY", r.end_date))])
    error_message = "capacity_reservations: end_date must be an RFC 3339 UTC time stamp, YYYY-MM-DDThh:mm:ssZ (omit it for no end date)."
  }
}

variable "existing_capacity_reservation_ids" {
  description = <<-EOT
    Targeted capacity reservations that the PAI administrator created outside this root (for example in the console)
    for PAI desktops and owns. This root adds pai:protected=true and pai:capacity-use=edh-desktops to each, so the
    guardrail protects it and still lets EDH launch reserved desktops into it, and removes the two tags again on
    destroy. Never list a reservation that EDH created (the plan refuses one with edh: tags), one designated for
    another use, or one another team uses. Needs tag:GetResources, ec2:CreateTags and ec2:DeleteTags on them.
    `pai edh admin bundle verify --aws` checks that each is targeted, active and tagged, and prints its edh.reserved
    settings.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.existing_capacity_reservation_ids : can(regex("^cr-[0-9a-f]+$", id))])
    error_message = "existing_capacity_reservation_ids entries must be capacity reservation ids (cr-...)."
  }

  validation {
    condition     = length(distinct(var.existing_capacity_reservation_ids)) == length(var.existing_capacity_reservation_ids) && length(var.existing_capacity_reservation_ids) <= 100
    error_message = "existing_capacity_reservation_ids must list each reservation once, at most 100 (one tagging API read covers them all)."
  }
}

# --- Desktops: EDH catalog values rendered into bundle steps OP-C2 to OP-C4 (PAI images and stacks are optional) ---

variable "desktop_project" {
  description = "EDH project for PAI desktops (bundle step OP-C4.1). Its budget link is the desktop budget of budgets.tf; users create their desktops in it on EDH's default Ubuntu 24.04 stack."
  type        = string
  default     = "pai"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9_-]{0,63}$", var.desktop_project))
    error_message = "desktop_project uses lowercase letters, digits, '-' and '_'."
  }
}

variable "desktop_instance_types" {
  description = "Exact GPU sizes of the optional PAI GPU profile pai-gpu for PAI desktop images (bundle step OP-C2; one GPU each; no wildcards, which would also offer multi-GPU sizes). Default: the single-GPU sizes of the g6e and g7 families; choose the families your team uses, and check that the Region offers each size (`pai edh admin stack create --dry-run` checks them against the cluster's allow and deny lists and the Region). Reservation instance types are added automatically."
  type        = list(string)
  default     = ["g6e.xlarge", "g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge", "g6e.16xlarge", "g7.2xlarge", "g7.4xlarge", "g7.8xlarge"]

  validation {
    condition     = length(var.desktop_instance_types) > 0 && alltrue([for t in var.desktop_instance_types : can(regex("^[a-z0-9-]+\\.[a-z0-9]+$", t)) && !strcontains(t, "metal")])
    error_message = "desktop_instance_types must list exact, non-metal EC2 sizes such as g6e.4xlarge."
  }
}

variable "enable_desktop_containers" {
  description = "Create the read-only ECR pull policy for EDH's desktop role (bundle step OP-I3): EDH desktops can then pull PAI container images with their instance role. The one-time setup attaches it; PAI never does."
  type        = bool
  default     = false
}

variable "desktop_ecr_repository_prefix" {
  description = "ECR repository prefix that EDH desktops may pull from (repository/<prefix>/*). Default: project_name."
  type        = string
  default     = null

  validation {
    condition     = var.desktop_ecr_repository_prefix == null ? true : can(regex("^[a-z0-9]+(?:[._-][a-z0-9]+)*$", var.desktop_ecr_repository_prefix))
    error_message = "desktop_ecr_repository_prefix must be an ECR repository namespace such as physical-ai."
  }
}

variable "lite_instance_types" {
  description = "Exact GPU sizes of the optional lite VDI profile pai-gpu-lite (bundle step OP-C2)."
  type        = list(string)
  default     = ["g6.4xlarge", "g6.8xlarge"]

  validation {
    condition     = alltrue([for t in var.lite_instance_types : can(regex("^[a-z0-9-]+\\.[a-z0-9]+$", t)) && !strcontains(t, "metal")])
    error_message = "lite_instance_types must list exact, non-metal EC2 sizes such as g6.4xlarge."
  }
}

variable "stack_ami_ids" {
  description = "Desktop image AMIs from the image bake: candidate (tested in project pai-image-bake) and promoted (used by the user stacks). The optional steps OP-C3.2 to OP-C4.3 stay pending until they are set."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k, v in var.stack_ami_ids : contains(["candidate", "promoted"], k) && can(regex("^ami-[0-9a-f]+$", v))])
    error_message = "stack_ami_ids keys are candidate and promoted; values are AMI ids (ami-...)."
  }
}

# --- Budgets ---

variable "desktop_budget_limit_usd" {
  description = "Monthly cost budget in USD for PAI desktops (filtered on EDH's edh:JobProject cost tag). EDH links project desktop_project to it (bundle step OP-C4.1) and refuses new desktops while it is exceeded."
  type        = number

  validation {
    condition     = var.desktop_budget_limit_usd > 0
    error_message = "desktop_budget_limit_usd must be greater than 0."
  }
}

variable "training_budget_limit_usd" {
  description = "Optional monthly cost budget in USD for PAI training (filtered on the Component cost tag: isaac-lab, gr00t). null: no training budget."
  type        = number
  default     = null

  validation {
    condition     = var.training_budget_limit_usd == null ? true : var.training_budget_limit_usd > 0
    error_message = "training_budget_limit_usd must be greater than 0 when set."
  }
}

variable "budget_alert_emails" {
  description = "E-mail addresses that receive budget alerts (50, 80 and 100 percent actual, 100 percent forecast). At most 10."
  type        = list(string)
  default     = []

  validation {
    condition     = length(var.budget_alert_emails) <= 10 && alltrue([for e in var.budget_alert_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "budget_alert_emails must be at most 10 e-mail addresses."
  }
}

variable "budget_alert_sns_topic_arn" {
  description = "Optional SNS topic for budget alerts. Its topic policy must allow budgets.amazonaws.com to publish, and it must not use the AWS managed aws/sns key."
  type        = string
  default     = null

  validation {
    condition     = var.budget_alert_sns_topic_arn == null ? true : can(regex("^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}$", var.budget_alert_sns_topic_arn))
    error_message = "budget_alert_sns_topic_arn must be an SNS topic ARN."
  }
}

# --- Bundle ---

variable "bundle_revision" {
  description = "Revision number of the one-time setup bundle. null (default): automatic, the previous revision plus one whenever the bundle content changes (read from /<project_name>/edh/bundle-revision)."
  type        = number
  default     = null

  validation {
    condition     = var.bundle_revision == null ? true : (var.bundle_revision >= 1 && floor(var.bundle_revision) == var.bundle_revision)
    error_message = "bundle_revision must be a whole number of at least 1, or null for automatic numbering."
  }
}

variable "write_bundle_files" {
  description = "Write the bundle (runbook, JSON steps, inputs of edh-on-aws/operator) into bundle_output_dir on every apply. The files hold account-specific ids: never commit them."
  type        = bool
  default     = true
}

variable "bundle_output_dir" {
  description = "Directory for the bundle files. null: ./build next to this root, which Git ignores."
  type        = string
  default     = null
}

variable "discover_portal_certificate" {
  description = "Read the certificate ARN of EDH's HTTPS listener (port 443 of the EDH load balancer), so the bundle and outputs can show the one command that prints the TLS pin for the CLI."
  type        = bool
  default     = true
}
