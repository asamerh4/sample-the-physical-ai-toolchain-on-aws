# =============================================================================
# PAI network.
#
# edh_vpc (default): PAI-owned private subnets inside the EDH VPC, carved from pai_secondary_cidr after the
# one-time setup has associated that CIDR with the EDH VPC (bundle step OP-N1). One subnet per Availability
# Zone that holds an EDH private subnet. The subnets never assign public IP addresses, and their PAI route
# tables send 0.0.0.0/0 only to the NAT gateway that EDH's own private route table of the same zone uses (the
# existing EDH NAT path): there is no route to an internet gateway. Nothing here changes an EDH subnet,
# route table, NAT gateway or security group.
#
# The subnets are created only once the association exists, so the first apply (before OP-N1 is done)
# renders the bundle without failing. Foundation and components see the subnets only after the
# guardrail is attached (network release in ssm.tf).
#
# peered: PAI keeps the Foundation's own VPC and requests a VPC peering connection to the EDH VPC
# (auto_accept = false). The one-time setup accepts it and adds the EDH-side routes (OP-P1, OP-P2).
# =============================================================================

locals {
  pai_in_edh_vpc = var.edh_topology == "edh_vpc"

  # Never overlapped by the PAI CIDR: the EDH installer and OSMO default, the Foundation default, EDH's mesh overlay.
  always_blocked_cidrs = ["10.0.0.0/16", "10.1.0.0/16", "100.64.0.0/16"]

  pai_cidr_prefix = var.pai_secondary_cidr == null ? 0 : tonumber(split("/", var.pai_secondary_cidr)[1])

  # Two CIDRs overlap when both mask to the same network at the shorter of the two prefix lengths.
  pai_cidr_conflicts = var.pai_secondary_cidr == null ? [] : [
    for c in distinct(concat([for v in local.edh_vpc_cidrs : v if v != var.pai_secondary_cidr], local.always_blocked_cidrs, var.additional_blocked_cidrs)) : c
    if cidrsubnet("${cidrhost(c, 0)}/${min(tonumber(split("/", c)[1]), local.pai_cidr_prefix)}", 0, 0) ==
    cidrsubnet("${cidrhost(var.pai_secondary_cidr, 0)}/${min(tonumber(split("/", c)[1]), local.pai_cidr_prefix)}", 0, 0)
  ]

  # True once the secondary CIDR is associated with the EDH VPC (bundle step OP-N1 of the one-time setup).
  pai_cidr_associated = local.pai_in_edh_vpc && var.pai_secondary_cidr != null && contains(local.edh_vpc_cidrs, var.pai_secondary_cidr)

  # The planned PAI subnets, one per EDH Availability Zone (rendered into the bundle even before OP-N1).
  pai_subnet_plan = local.pai_in_edh_vpc && var.pai_secondary_cidr != null ? {
    for i, az in local.edh_azs : az => {
      index = i
      az    = az
      az_id = lookup(local.az_id_by_name, az, null)
      cidr  = try(cidrsubnet(var.pai_secondary_cidr, var.pai_subnet_newbits, i), null)
      name  = "${local.prefix}-private-${i + 1}"
    }
  } : {}

  # The subnets that exist (or are created in this apply).
  pai_subnets_active = local.pai_cidr_associated ? local.pai_subnet_plan : {}

  pai_nat_by_az = { for az, s in local.pai_subnet_plan : az => lookup(local.edh_nat_by_az, az, null) }

  pai_subnet_tags = merge(local.common_tags, local.pai_protected_tags, {
    "pai:network"                     = local.prefix
    "kubernetes.io/role/internal-elb" = "1"
  })
}

# Holder of the network input checks; they stop the plan with a message that names the input.
resource "terraform_data" "network_inputs" {
  input = var.edh_topology

  lifecycle {
    precondition {
      condition     = !local.pai_in_edh_vpc || var.pai_secondary_cidr != null
      error_message = "edh_topology = \"edh_vpc\" needs pai_secondary_cidr (<network address>/<16 to 24>): a range you choose that overlaps no CIDR of the EDH VPC and no network PAI must reach."
    }
    precondition {
      condition     = length(local.pai_cidr_conflicts) == 0
      error_message = "pai_secondary_cidr ${coalesce(var.pai_secondary_cidr, "-")} overlaps ${join(", ", local.pai_cidr_conflicts)}. Choose a range that overlaps no CIDR of the EDH VPC, 10.0.0.0/16, 10.1.0.0/16, 100.64.0.0/16 or additional_blocked_cidrs."
    }
    precondition {
      condition     = !local.pai_in_edh_vpc || var.pai_secondary_cidr == null || pow(2, var.pai_subnet_newbits) >= length(local.edh_azs)
      error_message = "pai_subnet_newbits = ${var.pai_subnet_newbits} leaves room for ${pow(2, var.pai_subnet_newbits)} subnets, but the EDH cluster has private subnets in ${length(local.edh_azs)} Availability Zones."
    }
    precondition {
      condition     = var.pai_secondary_cidr == null || local.pai_cidr_prefix + var.pai_subnet_newbits <= 28
      error_message = "pai_secondary_cidr plus pai_subnet_newbits gives subnets smaller than /28, the smallest subnet AWS allows."
    }
    precondition {
      condition     = alltrue([for id in keys(var.vpc_bpa_subnet_exclusions) : contains(local.edh_public_subnet_ids, id)])
      error_message = "vpc_bpa_subnet_exclusions may only name EDH public subnets (${join(", ", local.edh_public_subnet_ids)}). PAI subnets are private and never need a Block Public Access exclusion."
    }
    precondition {
      condition     = local.pai_in_edh_vpc || local.pai_foundation_vpc_id != null
      error_message = "edh_topology = \"peered\" needs the Foundation's network (/${var.project_name}/vpc-id). Apply foundation/infra first."
    }
    precondition {
      condition     = local.pai_in_edh_vpc || length(local.peered_cidr_conflicts) == 0
      error_message = "The Foundation VPC CIDRs overlap the EDH VPC (${join(", ", local.peered_cidr_conflicts)}), so the two VPCs cannot be peered. Use edh_topology = \"edh_vpc\" or a Foundation VPC with another CIDR."
    }
  }
}

# --- edh_vpc: PAI subnets and route tables (created after bundle step OP-N1) ---

resource "aws_subnet" "pai" {
  for_each = local.pai_subnets_active

  vpc_id                          = local.edh_vpc_id
  availability_zone               = each.key
  cidr_block                      = each.value.cidr
  map_public_ip_on_launch         = false
  assign_ipv6_address_on_creation = false

  tags = merge(local.pai_subnet_tags, { Name = each.value.name })

  lifecycle {
    precondition {
      condition     = !local.edh_vpc_created_by_edh || var.acknowledge_edh_vpc_lifecycle
      error_message = "The EDH installer created VPC ${coalesce(local.edh_vpc_name, "-")}, so EDH's uninstaller manages it. Set acknowledge_edh_vpc_lifecycle = true to confirm that PAI (this root) is removed before EDH is ever uninstalled; until then no PAI subnet is created."
    }
    precondition {
      condition     = each.value.cidr != null
      error_message = "No room for a PAI subnet in ${each.key}: increase pai_subnet_newbits or use a larger pai_secondary_cidr."
    }
  }

  depends_on = [terraform_data.edh_contract, terraform_data.network_inputs]
}

# PAI-owned route tables, without in-line routes, so routes that the one-time setup adds for the S3 gateway
# endpoint (bundle step OP-N4) are not removed by the next apply.
resource "aws_route_table" "pai" {
  for_each = local.pai_subnets_active

  vpc_id = local.edh_vpc_id
  tags   = merge(local.common_tags, local.pai_protected_tags, { Name = each.value.name, "pai:network" = local.prefix })

  depends_on = [terraform_data.edh_contract]
}

# Default route to EDH's NAT gateway (the NAT that EDH's private route table in the same zone uses).
resource "aws_route" "pai_default" {
  for_each = local.pai_subnets_active

  route_table_id         = aws_route_table.pai[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = local.pai_nat_by_az[each.key]

  lifecycle {
    precondition {
      condition     = local.pai_nat_by_az[each.key] != null
      error_message = "EDH's private route table in ${each.key} has no 0.0.0.0/0 route to a NAT gateway, so there is no EDH NAT path for the PAI subnet there. PAI subnets never route to an internet gateway."
    }
  }
}

resource "aws_route_table_association" "pai" {
  for_each = local.pai_subnets_active

  subnet_id      = aws_subnet.pai[each.key].id
  route_table_id = aws_route_table.pai[each.key].id
}

locals {
  pai_subnet_ids_by_az      = { for az, s in aws_subnet.pai : az => s.id }
  pai_route_table_ids_by_az = { for az, rt in aws_route_table.pai : az => rt.id }
  # PAI subnet ids in Availability Zone order, for the Foundation's existing-network mode.
  pai_private_subnet_ids = [for az in sort(keys(aws_subnet.pai)) : aws_subnet.pai[az].id]
}

# --- peered: the PAI side of a VPC peering connection ---

data "aws_vpc" "pai" {
  count = !local.pai_in_edh_vpc && local.pai_foundation_vpc_id != null ? 1 : 0
  id    = local.pai_foundation_vpc_id
}

locals {
  pai_vpc_cidrs = !local.pai_in_edh_vpc ? try([for a in data.aws_vpc.pai[0].cidr_block_associations : a.cidr_block if a.state == "associated"], []) : []

  peered_cidr_conflicts = flatten([
    for p in local.pai_vpc_cidrs : [
      for e in local.edh_vpc_cidrs : "${p} and ${e}"
      if cidrsubnet("${cidrhost(p, 0)}/${min(tonumber(split("/", p)[1]), tonumber(split("/", e)[1]))}", 0, 0) ==
      cidrsubnet("${cidrhost(e, 0)}/${min(tonumber(split("/", p)[1]), tonumber(split("/", e)[1]))}", 0, 0)
    ]
  ])
}

# A request only: the one-time setup accepts it (bundle step OP-P1). PAI never accepts into the EDH VPC.
resource "aws_vpc_peering_connection" "edh" {
  count = !local.pai_in_edh_vpc && local.edh_ready && local.pai_foundation_vpc_id != null ? 1 : 0

  vpc_id      = local.pai_foundation_vpc_id
  peer_vpc_id = local.edh_vpc_id
  auto_accept = false

  tags = merge(local.common_tags, local.pai_protected_tags, { Name = "${local.prefix}-to-${var.edh_cluster_id}" })

  depends_on = [terraform_data.network_inputs]
}
