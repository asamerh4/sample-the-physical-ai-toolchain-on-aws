# =============================================================================
# VPC: Shared networking for GPU Batch compute (Isaac Lab, GR00T, etc.)
# 2 public subnets (NAT gateway) + 3 private subnets (Batch instances)
#
# network_mode = "existing" builds none of this. The Foundation then publishes an existing VPC and its private
# subnets, read from the SSM parameter existing_network_release_parameter ({vpc_id, private_subnet_ids} as
# JSON). edh-on-aws/ writes that parameter for the PAI subnets in an EDH cluster's VPC, and only once its
# guardrail protects them.
# =============================================================================

locals {
  create_network = var.network_mode == "create"

  network_release    = local.create_network ? null : jsondecode(data.aws_ssm_parameter.network_release[0].value)
  vpc_id             = local.create_network ? aws_vpc.main[0].id : local.network_release.vpc_id
  private_subnet_ids = local.create_network ? aws_subnet.private[*].id : tolist(local.network_release.private_subnet_ids)
}

data "aws_ssm_parameter" "network_release" {
  count = local.create_network ? 0 : 1
  name  = var.existing_network_release_parameter

  lifecycle {
    precondition {
      condition     = try(length(var.existing_network_release_parameter) > 0, false)
      error_message = "network_mode = \"existing\" needs existing_network_release_parameter: the SSM parameter with {vpc_id, private_subnet_ids} (edh-on-aws/ writes /<project_name>/edh/network-release once its guardrail is attached)."
    }
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

resource "aws_vpc" "main" {
  count = local.create_network ? 1 : 0

  cidr_block           = "10.1.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name        = "${local.prefix}-vpc"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- Public Subnets ---

resource "aws_subnet" "public" {
  count                   = local.create_network ? 2 : 0
  vpc_id                  = aws_vpc.main[0].id
  cidr_block              = cidrsubnet(aws_vpc.main[0].cidr_block, 8, count.index)
  availability_zone       = data.aws_availability_zones.available.names[count.index]
  map_public_ip_on_launch = true

  tags = {
    Name        = "${local.prefix}-public-${count.index + 1}"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- Private Subnets ---

resource "aws_subnet" "private" {
  count             = local.create_network ? 3 : 0
  vpc_id            = aws_vpc.main[0].id
  cidr_block        = cidrsubnet(aws_vpc.main[0].cidr_block, 8, count.index + 10)
  availability_zone = data.aws_availability_zones.available.names[count.index]

  tags = {
    Name        = "${local.prefix}-private-${count.index + 1}"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- Internet Gateway ---

resource "aws_internet_gateway" "main" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  tags = {
    Name        = "${local.prefix}-igw"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- Elastic IP for NAT Gateway ---

resource "aws_eip" "nat" {
  count = local.create_network ? 1 : 0

  domain = "vpc"

  tags = {
    Name        = "${local.prefix}-nat-eip"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- NAT Gateway (single, in first public subnet) ---

resource "aws_nat_gateway" "main" {
  count = local.create_network ? 1 : 0

  allocation_id = aws_eip.nat[0].id
  subnet_id     = aws_subnet.public[0].id

  tags = {
    Name        = "${local.prefix}-nat"
    Project     = var.project_name
    Environment = var.environment
  }

  depends_on = [aws_internet_gateway.main]
}

# --- Route Tables ---

resource "aws_route_table" "public" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main[0].id
  }

  tags = {
    Name        = "${local.prefix}-public-rt"
    Project     = var.project_name
    Environment = var.environment
  }
}

resource "aws_route_table" "private" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.main[0].id
  }

  tags = {
    Name        = "${local.prefix}-private-rt"
    Project     = var.project_name
    Environment = var.environment
  }
}

# --- Route Table Associations ---

resource "aws_route_table_association" "public" {
  count          = local.create_network ? 2 : 0
  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public[0].id
}

resource "aws_route_table_association" "private" {
  count          = local.create_network ? 3 : 0
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private[0].id
}

# --- SSM Parameters (so downstream components discover the VPC) ---

resource "aws_ssm_parameter" "vpc_id" {
  name  = "/${var.project_name}/vpc-id"
  type  = "String"
  value = local.vpc_id

  lifecycle {
    precondition {
      condition     = can(regex("^vpc-[0-9a-f]+$", local.vpc_id))
      error_message = "The network release names no VPC id (vpc_id)."
    }
  }
}

resource "aws_ssm_parameter" "private_subnet_ids" {
  name  = "/${var.project_name}/private-subnet-ids"
  type  = "StringList"
  value = join(",", local.private_subnet_ids)

  lifecycle {
    precondition {
      condition     = length(local.private_subnet_ids) > 0 && alltrue([for s in local.private_subnet_ids : can(regex("^subnet-[0-9a-f]+$", s))])
      error_message = "The network release names no private subnet ids (private_subnet_ids)."
    }
  }
}

# The network resources gained a count (network_mode); deployments from before keep their objects.
moved {
  from = aws_vpc.main
  to   = aws_vpc.main[0]
}

moved {
  from = aws_internet_gateway.main
  to   = aws_internet_gateway.main[0]
}

moved {
  from = aws_eip.nat
  to   = aws_eip.nat[0]
}

moved {
  from = aws_nat_gateway.main
  to   = aws_nat_gateway.main[0]
}

moved {
  from = aws_route_table.public
  to   = aws_route_table.public[0]
}

moved {
  from = aws_route_table.private
  to   = aws_route_table.private[0]
}
