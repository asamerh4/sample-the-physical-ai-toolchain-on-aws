# Step OP-N1: associate the PAI secondary CIDR with the EDH VPC. PAI creates its own private subnets in it
# afterwards (steps OP-N2 and OP-N3, applied by the PAI administrator); nothing else in the EDH VPC changes.

resource "aws_vpc_ipv4_cidr_block_association" "pai" {
  count = var.pai_secondary_cidr == null ? 0 : 1

  vpc_id     = var.edh_vpc_id
  cidr_block = var.pai_secondary_cidr

  lifecycle {
    precondition {
      condition     = var.edh_vpc_id != null
      error_message = "pai_secondary_cidr is set but edh_vpc_id is not: the bundle is incomplete."
    }
  }

  depends_on = [terraform_data.bundle_matches_cluster]
}
