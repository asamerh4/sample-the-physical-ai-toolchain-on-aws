# =============================================================================
# edh-on-aws/infra: the PAI side of the EDH integration (applied by the PAI administrator).
#
# Ownership rule: this root reads the EDH cluster (SSM /edh/<cluster_id>/..., EC2 and IAM descriptions) and
# writes PAI-owned resources only: what it creates, plus two tags on the capacity reservations that the PAI
# administrator owns and lists in existing_capacity_reservation_ids (never on one that EDH created). Everything
# that changes an EDH-owned resource (the CIDR association of the EDH VPC, attachments to EDH roles, EDH
# prefix-list entries, EDH configuration) is a numbered step of the one-time setup (bundle.tf), applied once by
# whoever installs EDH and PAI, with admin rights on the EDH side, for example through ../operator.
# tests/test_edh_ownership_boundary.py enforces the rule.
#
# File map:
#   discovery.tf   read-only discovery of the EDH cluster
#   network.tf     PAI private subnets in the secondary CIDR (after bundle step OP-N1), PAI route tables to
#                  EDH's NAT path; the peering request in the "peered" topology
#   guardrail.tf   the pai-edh-guardrail deny policy, created unattached (bundle step OP-I1)
#   odcr.tf        optional targeted capacity reservations for "reserved" desktops, and the desktop tags on
#                  existing PAI-owned reservations
#   budgets.tf     desktop and training budgets
#   ssm.tf         /<project_name>/edh/* parameters, including the network release behind the guardrail gate
#   checks.tf      warnings that name the pending bundle step
#   bundle.tf      the one-time setup (JSON steps and a Markdown runbook) in ./build
#   containers.tf  the read-only ECR pull policy for EDH's desktop role (bundle step OP-I3)
#   batch_front_door*.tf  the optional Batch front door: one queue per published PAI Batch component, the job
#                         definitions of the catalog entries, the stable submit policy (bundle step OP-I2)
#   catalog.tf     the training-job catalog: reads the catalog lock and the image lock, decides what is deployable
#   catalog_roles.tf      one job role per deployed catalog entry (modules/catalog-iam)
#   run_records.tf the run-records bucket and its unattached read policy (bundle step OP-I4)
#   catalog_outputs.tf    /<project_name>/edh/job-catalog parameters and the catalog outputs
#   desktop_software*.tf  the PAI desktop software: the SSM documents rendered by ../desktop/render.py (and their
#                         runtime library), their log group, the settings parameter /<project_name>/edh/desktop-software
#                         and the unattached user, desktop read and image policies (bundle steps OP-A1 and OP-I3)
# =============================================================================

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  prefix     = "${var.project_name}-${var.environment}"

  common_tags = {
    Project     = var.project_name
    Environment = var.environment
    Component   = "edh-integration"
  }

  # pai:protected is the key of the guardrail deny (guardrail.tf). Only PAI sets it; EDH roles may neither
  # change resources that carry it nor add or remove the key.
  pai_protected_tags = {
    "pai:protected"  = "true"
    "pai:managed-by" = "edh-on-aws/infra"
  }

  # Every capacity reservation that backs reserved desktops carries both tags (odcr.tf): pai:protected keeps EDH's
  # roles from cancelling, modifying or re-tagging it, and pai:capacity-use=edh-desktops exempts it, and only it,
  # from the guardrail's launch denial (DenyLaunchIntoPaiReservations in guardrail.tf).
  desktop_reservation_tags = {
    "pai:protected"    = "true"
    "pai:capacity-use" = "edh-desktops"
  }
}
