# =============================================================================
# edh-on-aws/operator: the AWS steps on the EDH side of the PAI one-time setup.
#
# Applied once, in the one-time setup, by whoever installs EDH and PAI, with AWS credentials that may change
# EDH's VPC and roles and with their own state (backend.tf.example). There is no ongoing operator role, and PAI
# automation never applies this root. It does exactly what the PAI bundle says, for its AWS-resource steps:
#   OP-N1  associate the PAI secondary CIDR with the EDH VPC          (network.tf)
#   OP-I1  attach the PAI guardrail to EDH roles                       (iam.tf)
#   OP-I2  attach the PAI Batch submit policy to EDH's controller role (iam.tf)
#   OP-I3  attach the PAI desktop policies to EDH's desktop role       (iam.tf: ECR pulls, desktop software reads)
#   OP-I4  attach the run-records read policy to EDH's desktop role    (iam.tf, optional)
#   OP-N8  add client CIDRs to EDH's Clients prefix list               (prefix_lists.tf)
# The other bundle steps use the EDH admin portal, `pai edh` with an EDH administrator's own token, or the AWS CLI.
# =============================================================================

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

# The bundle must belong to this account and to this EDH cluster's VPC (read only).
data "aws_ssm_parameters_by_path" "edh_configuration" {
  path      = "/edh/${var.edh_cluster_id}/configuration"
  recursive = false
}

locals {
  edh_cfg = zipmap(
    [for n in data.aws_ssm_parameters_by_path.edh_configuration.names : trimprefix(n, "/edh/${var.edh_cluster_id}/configuration/")],
    nonsensitive(data.aws_ssm_parameters_by_path.edh_configuration.values)
  )
}

resource "terraform_data" "bundle_matches_cluster" {
  input = var.bundle_digest

  lifecycle {
    precondition {
      condition     = lookup(local.edh_cfg, "AWSAccountId", "") == data.aws_caller_identity.current.account_id
      error_message = "These inputs are for EDH cluster ${var.edh_cluster_id}, which is not installed in this account and Region (${var.aws_region})."
    }
    precondition {
      condition     = var.edh_vpc_id == null || lookup(local.edh_cfg, "VpcId", "") == var.edh_vpc_id
      error_message = "The bundle names VPC ${coalesce(var.edh_vpc_id, "-")}, but EDH cluster ${var.edh_cluster_id} runs in ${lookup(local.edh_cfg, "VpcId", "?")}. Ask the PAI administrator for a current bundle."
    }
  }
}
