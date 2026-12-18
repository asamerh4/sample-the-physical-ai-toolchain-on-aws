# Read-only discovery. This root reads PAI-owned parameters only: /<project_name>/edh/* as edh-on-aws/infra
# publishes it from its own read of EDH's configuration (and the job catalog's summary, for the run-records
# bucket), and the Foundation's bucket names. It never reads or writes
# EDH's own parameter tree. A missing parameter is no error (by-path reads); the preconditions in main.tf say what to
# set instead.

data "aws_eks_cluster" "this" {
  name = var.cluster_name
}

# Never decrypted: only plain String parameters are read, and only the values below are unwrapped.
data "aws_ssm_parameters_by_path" "pai_edh" {
  path            = "/${var.project_name}/edh"
  recursive       = false
  with_decryption = false
}

data "aws_ssm_parameters_by_path" "foundation" {
  path            = "/${var.project_name}"
  recursive       = false
  with_decryption = false
}

# The EDH pools: managed node groups that the cluster's own root labeled pai.edh/pool=<pool>.
data "aws_eks_node_groups" "this" {
  count        = var.gpu_pools == null ? 1 : 0
  cluster_name = var.cluster_name
}

data "aws_eks_node_group" "this" {
  for_each = var.gpu_pools == null ? toset(data.aws_eks_node_groups.this[0].names) : toset([])

  cluster_name    = var.cluster_name
  node_group_name = each.value
}

locals {
  # The provider marks by-path values sensitive. Only these non-secret String values (an id, an ARN, bucket names)
  # are unwrapped, by name; nothing else of either tree is used.
  pai_edh_names    = data.aws_ssm_parameters_by_path.pai_edh.names
  foundation_names = data.aws_ssm_parameters_by_path.foundation.names
  pai_edh = {
    for key in ["cluster-id", "controller-role-arn", "job-catalog"] : key => nonsensitive(data.aws_ssm_parameters_by_path.pai_edh.values[index(local.pai_edh_names, "/${var.project_name}/edh/${key}")])
    if contains(local.pai_edh_names, "/${var.project_name}/edh/${key}")
  }
  foundation = {
    for key in ["checkpoints-bucket", "datasets-bucket"] : key => nonsensitive(data.aws_ssm_parameters_by_path.foundation.values[index(local.foundation_names, "/${var.project_name}/${key}")])
    if contains(local.foundation_names, "/${var.project_name}/${key}")
  }

  published_cluster_id = lookup(local.pai_edh, "cluster-id", null)
  published_role_arn   = lookup(local.pai_edh, "controller-role-arn", null)
  # The job catalog's summary (edh-on-aws/infra): only the run-records bucket's name is used.
  published_records_bucket = try(tostring(jsondecode(local.pai_edh["job-catalog"]).buckets.records), null)

  edh_pool_node_groups = {
    for name, ng in data.aws_eks_node_group.this : name => ng if contains(keys(ng.labels), "pai.edh/pool")
  }
  discovered_pools = {
    for pool in distinct([for ng in values(local.edh_pool_node_groups) : ng.labels["pai.edh/pool"]]) : pool => {
      instance_types = sort(distinct(flatten([for ng in values(local.edh_pool_node_groups) : ng.instance_types if ng.labels["pai.edh/pool"] == pool])))
      max_nodes      = sum([for ng in values(local.edh_pool_node_groups) : ng.scaling_config[0].max_size if ng.labels["pai.edh/pool"] == pool])
    }
  }
}
