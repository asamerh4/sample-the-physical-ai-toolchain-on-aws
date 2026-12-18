# =============================================================================
# Read-only discovery of the EDH cluster. Nothing in this file writes anything.
#
# The EDH installer publishes its configuration under /edh/<cluster_id>/ in SSM Parameter Store (plain
# String values, lists stored as Python literals such as ['subnet-a', 'subnet-b']). PAI never writes there.
# The PAI administrator needs ssm:GetParametersByPath on parameter/edh/<cluster_id> and
# parameter/edh/<cluster_id>/*, plus the EC2, ELB and IAM read calls of the data sources below.
# =============================================================================

locals {
  edh_prefix = "/edh/${var.edh_cluster_id}"

  # Keys of /edh/<cluster_id>/configuration/ that this root needs. A missing key stops the plan with its name.
  edh_required_keys = [
    "AWSAccountId", "Region", "ClusterId", "Version", "VpcId", "PrivateSubnets", "PublicSubnets",
    "ControllerIAMRole", "ControllerIAMRoleArn", "VdiNodeIAMRole", "VdiNodeSecurityGroup",
    "LoadBalancerDNSName",
  ]
}

data "aws_ssm_parameters_by_path" "edh_root" {
  path      = local.edh_prefix
  recursive = false
}

data "aws_ssm_parameters_by_path" "edh_configuration" {
  path      = "${local.edh_prefix}/configuration"
  recursive = false
}

data "aws_ssm_parameters_by_path" "edh_dcv" {
  path      = "${local.edh_prefix}/dcv"
  recursive = false
}

locals {
  # The provider marks by-path values sensitive; EDH keeps only non-secret configuration in this tree, and
  # the bundle must stay readable, so the values are unwrapped here.
  edh_root = zipmap(
    [for n in data.aws_ssm_parameters_by_path.edh_root.names : trimprefix(n, "${local.edh_prefix}/")],
    nonsensitive(data.aws_ssm_parameters_by_path.edh_root.values)
  )
  edh_cfg = zipmap(
    [for n in data.aws_ssm_parameters_by_path.edh_configuration.names : trimprefix(n, "${local.edh_prefix}/configuration/")],
    nonsensitive(data.aws_ssm_parameters_by_path.edh_configuration.values)
  )
  edh_dcv = zipmap(
    [for n in data.aws_ssm_parameters_by_path.edh_dcv.names : trimprefix(n, "${local.edh_prefix}/dcv/")],
    nonsensitive(data.aws_ssm_parameters_by_path.edh_dcv.values)
  )

  edh_missing_keys  = [for k in local.edh_required_keys : k if !contains(keys(local.edh_cfg), k)]
  edh_cdk_completed = lookup(local.edh_root, "cdk_completed", "") == "true"
  edh_same_account  = lookup(local.edh_cfg, "AWSAccountId", "") == local.account_id && lookup(local.edh_cfg, "Region", "") == var.aws_region
  edh_ready         = local.edh_cdk_completed && length(local.edh_missing_keys) == 0 && local.edh_same_account

  edh_private_subnet_ids = local.edh_ready ? try(tolist(jsondecode(replace(local.edh_cfg["PrivateSubnets"], "'", "\""))), []) : []
  edh_public_subnet_ids  = local.edh_ready ? try(tolist(jsondecode(replace(local.edh_cfg["PublicSubnets"], "'", "\""))), []) : []

  edh_vpc_id               = local.edh_ready ? local.edh_cfg["VpcId"] : null
  edh_version              = lookup(local.edh_cfg, "Version", null)
  edh_controller_role_name = lookup(local.edh_cfg, "ControllerIAMRole", null)
  edh_controller_role_arn  = lookup(local.edh_cfg, "ControllerIAMRoleArn", null)
  edh_vdi_role_name        = lookup(local.edh_cfg, "VdiNodeIAMRole", null)
  edh_vdi_sg_id            = lookup(local.edh_cfg, "VdiNodeSecurityGroup", null)
  edh_portal_host          = lookup(local.edh_cfg, "LoadBalancerDNSName", null)
  edh_portal_url           = local.edh_portal_host == null ? null : "https://${local.edh_portal_host}"
  edh_high_scale           = lookup(local.edh_dcv, "high_scale_enabled", "false") == "true"


  # EDH Lambda functions whose roles hold account-wide EC2 rights; the runbook shows how to find their roles.
  edh_lambda_function_arns = compact([for k in ["NestedVirtLauncherLambda"] : lookup(local.edh_cfg, k, "")])
}

# Holder of the discovery preconditions: they stop the plan with a message that names what is wrong.
resource "terraform_data" "edh_contract" {
  input = var.edh_cluster_id

  lifecycle {
    precondition {
      condition     = length(data.aws_ssm_parameters_by_path.edh_configuration.names) > 0
      error_message = "No EDH configuration found under ${local.edh_prefix}/configuration in ${var.aws_region}. Check edh_cluster_id and aws_region (the Region of the EDH cluster), and that this identity may call ssm:GetParametersByPath there."
    }
    precondition {
      condition     = local.edh_cdk_completed
      error_message = "EDH cluster ${var.edh_cluster_id} has not finished installing (${local.edh_prefix}/cdk_completed is not \"true\")."
    }
    precondition {
      condition     = length(local.edh_missing_keys) == 0
      error_message = "EDH discovery keys missing under ${local.edh_prefix}/configuration/: ${join(", ", local.edh_missing_keys)}."
    }
    precondition {
      condition     = local.edh_same_account
      error_message = "EDH and PAI must run in the same AWS account and Region: the cluster reports ${lookup(local.edh_cfg, "Region", "?")}, this root deploys to ${var.aws_region}."
    }
    precondition {
      condition     = lookup(local.edh_cfg, "ClusterId", var.edh_cluster_id) == var.edh_cluster_id
      error_message = "The configuration under ${local.edh_prefix} belongs to cluster ${lookup(local.edh_cfg, "ClusterId", "?")}."
    }
    precondition {
      condition     = !local.edh_ready || length(local.edh_private_subnet_ids) > 0
      error_message = "Could not read the EDH private subnets from ${local.edh_prefix}/configuration/PrivateSubnets."
    }
  }
}

# --- EDH network (read only) ---

data "aws_vpc" "edh" {
  count = local.edh_ready ? 1 : 0
  id    = local.edh_vpc_id
}

data "aws_subnet" "edh_private" {
  for_each = toset(local.edh_private_subnet_ids)
  id       = each.value
}

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  edh_vpc_name           = try(data.aws_vpc.edh[0].tags["Name"], "")
  edh_vpc_created_by_edh = can(regex("^edh-[A-Za-z0-9]{1,11}-VPC$", local.edh_vpc_name))
  edh_vpc_cidrs          = local.edh_ready ? [for a in data.aws_vpc.edh[0].cidr_block_associations : a.cidr_block if a.state == "associated"] : []

  az_id_by_name = zipmap(data.aws_availability_zones.available.names, data.aws_availability_zones.available.zone_ids)

  # One entry per Availability Zone that holds an EDH private subnet, sorted by name. PAI places one subnet
  # in each, and reserved desktops need an EDH private subnet in the reservation's zone.
  edh_azs                   = sort(distinct([for s in data.aws_subnet.edh_private : s.availability_zone]))
  edh_private_subnets_by_az = { for az in local.edh_azs : az => sort([for s in data.aws_subnet.edh_private : s.id if s.availability_zone == az]) }
}

# Route table of each EDH private subnet: its explicit association, otherwise the VPC's main table.
data "aws_route_tables" "edh_private_explicit" {
  for_each = toset(local.edh_private_subnet_ids)
  vpc_id   = local.edh_vpc_id

  filter {
    name   = "association.subnet-id"
    values = [each.value]
  }
}

data "aws_route_tables" "edh_main" {
  count  = local.edh_ready ? 1 : 0
  vpc_id = local.edh_vpc_id

  filter {
    name   = "association.main"
    values = ["true"]
  }
}

locals {
  edh_route_table_by_subnet = {
    for s in local.edh_private_subnet_ids : s => try(coalesce(
      one(data.aws_route_tables.edh_private_explicit[s].ids),
      one(data.aws_route_tables.edh_main[0].ids)
    ), null)
  }
}

data "aws_route_table" "edh_private" {
  for_each       = toset(compact(values(local.edh_route_table_by_subnet)))
  route_table_id = each.value
}

locals {
  # The NAT gateway behind each EDH private route table's default route: the "EDH NAT path" PAI reuses.
  edh_nat_by_route_table = {
    for id, rt in data.aws_route_table.edh_private : id => try(one([
      for r in rt.routes : r.nat_gateway_id if r.cidr_block == "0.0.0.0/0" && r.nat_gateway_id != null && r.nat_gateway_id != ""
    ]), null)
  }
  edh_nat_by_az = {
    for az in local.edh_azs : az => try(coalesce([
      for s in local.edh_private_subnets_by_az[az] : lookup(local.edh_nat_by_route_table, coalesce(local.edh_route_table_by_subnet[s], "-"), null)
    ]...), null)
  }
  edh_private_route_table_ids = sort(distinct(compact(values(local.edh_route_table_by_subnet))))
}

# --- EDH portal certificate (for the CLI's TLS pin) ---

data "aws_lb_listener" "edh_https" {
  count             = local.edh_ready && var.discover_portal_certificate && lookup(local.edh_cfg, "LoadBalancerArn", "") != "" ? 1 : 0
  load_balancer_arn = local.edh_cfg["LoadBalancerArn"]
  port              = 443
}

locals {
  edh_portal_certificate_arn = try(data.aws_lb_listener.edh_https[0].certificate_arn, null)
  # EDH's default portal name is the load balancer's own DNS name, served with EDH's self-signed certificate.
  edh_portal_default_name = local.edh_portal_host == null ? false : endswith(local.edh_portal_host, ".elb.amazonaws.com")
}

# --- EDH prefix lists (read only) ---

# Every EDH cluster's "trusted VPC" list in the account, used to prove that no EDH cluster trusts PAI's CIDR.
data "aws_ec2_managed_prefix_lists" "edh_vpc_trust" {
  filter {
    name   = "prefix-list-name"
    values = ["edh-*-VPC-IP_V4"]
  }
}

data "aws_ec2_managed_prefix_list" "edh_vpc_trust" {
  for_each = toset(data.aws_ec2_managed_prefix_lists.edh_vpc_trust.ids)
  id       = each.value
}

# The cluster's client list that gates EDH's internet-facing endpoints (target of bundle step OP-N8).
data "aws_ec2_managed_prefix_lists" "edh_clients" {
  filter {
    name   = "prefix-list-name"
    values = ["${var.edh_cluster_id}-Clients-IP_V4"]
  }
}

data "aws_ec2_managed_prefix_list" "edh_clients" {
  count = length(data.aws_ec2_managed_prefix_lists.edh_clients.ids) == 1 ? 1 : 0
  id    = one(data.aws_ec2_managed_prefix_lists.edh_clients.ids)
}

# --- EDH role attachments (read only; verify bundle step OP-I1) ---

data "aws_iam_role_policy_attachments" "edh_controller" {
  count     = local.edh_ready ? 1 : 0
  role_name = local.edh_controller_role_name
}

data "aws_iam_role_policy_attachments" "guardrail_extra" {
  for_each  = toset(var.guardrail_extra_role_names)
  role_name = each.value
}

# --- PAI's own parameters (Foundation network contract, and what this root published last time) ---

data "aws_ssm_parameters_by_path" "pai_foundation" {
  path      = "/${var.project_name}"
  recursive = false
}

data "aws_ssm_parameters_by_path" "pai_edh" {
  path      = "/${var.project_name}/edh"
  recursive = false
}

locals {
  pai_foundation = zipmap(
    [for n in data.aws_ssm_parameters_by_path.pai_foundation.names : trimprefix(n, "/${var.project_name}/")],
    nonsensitive(data.aws_ssm_parameters_by_path.pai_foundation.values)
  )
  pai_edh_published = zipmap(
    [for n in data.aws_ssm_parameters_by_path.pai_edh.names : trimprefix(n, "/${var.project_name}/edh/")],
    nonsensitive(data.aws_ssm_parameters_by_path.pai_edh.values)
  )
  pai_foundation_vpc_id = lookup(local.pai_foundation, "vpc-id", null)
}
