# =============================================================================
# EKS front door for EDH, one state per exposed PAI cluster:
#
#   terraform -chdir=edh-on-aws/eks init
#   terraform -chdir=edh-on-aws/eks apply -var-file=<cluster>.tfvars
#
# Order (each step is a separate apply):
#   1. edh-on-aws/infra, which publishes EDH's cluster id and controller role under /<project_name>/edh/.
#   2. The cluster's own root (for Cosmos: cosmos-on-aws/infra) with a supported Kubernetes version (1.36 or later),
#      the Pod Identity agent, NetworkPolicy enforcement, the EDH node pool and the API path from EDH's controller,
#      and without EDH's visibility tag (edh_cluster_ids = []).
#   3. This root. It writes /<project_name>/edh/eks/<cluster_name> with ready = true when everything exists.
#   4. The cluster's own root again with edh_cluster_ids set: it checks the ready metadata, then sets the tag
#      edh:visibility:<cluster_id>=true, and the cluster appears in EDH's "Amazon EKS Containers".
# Teardown is the reverse: remove the tag first (step 4 with edh_cluster_ids = []), then destroy this root.
# =============================================================================

locals {
  edh_cluster_ids = var.edh_cluster_ids != null ? var.edh_cluster_ids : compact([local.published_cluster_id])
  role_by_cluster = merge(
    local.published_cluster_id != null && local.published_role_arn != null ? { (local.published_cluster_id) = local.published_role_arn } : {},
    var.edh_controller_role_arns,
  )
  missing_roles        = [for id in local.edh_cluster_ids : id if !contains(keys(local.role_by_cluster), id)]
  controller_role_arns = distinct([for id in local.edh_cluster_ids : local.role_by_cluster[id] if contains(keys(local.role_by_cluster), id)])

  gpu_pools        = var.gpu_pools != null ? var.gpu_pools : local.discovered_pools
  outputs_bucket   = var.outputs_bucket != null ? var.outputs_bucket : lookup(local.foundation, "checkpoints-bucket", null)
  datasets_bucket  = lookup(local.foundation, "datasets-bucket", null)
  s3_read_prefixes = var.s3_read_prefixes != null ? var.s3_read_prefixes : (local.datasets_bucket == null ? [] : [{ bucket = local.datasets_bucket, prefix = "" }])

  # Catalog profiles (the output catalog_eks_profiles of edh-on-aws/infra) in the module's format. The policies
  # write AWS_REGION and AWS_DEFAULT_REGION themselves; the catalog marker becomes PAI_CATALOG (as in a Batch
  # definition: the entry's version and digest in its run record, and drift detection), a run-contract image gets
  # its contract as PAI_RUN_CONTRACT, and only an image without the run contract takes its entrypoint as the
  # container command.
  # null decodes to nothing; the variable's validation refuses JSON that is not an object of profiles.
  catalog = try(jsondecode(var.catalog_profiles_json), {})
  catalog_profiles = {
    for id, p in local.catalog : id => {
      image              = p.image
      tag_uri            = try(p.tag_uri, null)
      gpus               = p.gpus
      cpu                = p.cpu
      memory_gib         = p.memory_gib
      shm_mib            = try(coalesce(p.shm_mib, 2048), 2048)
      scratch_gib        = try(coalesce(p.scratch_gib, 0), 0)
      pool               = try(coalesce(p.pool, "gpu"), "gpu")
      max_runtime_s      = p.max_runtime_s
      default_runtime_s  = try(p.default_runtime_s, null)
      startup_s          = try(coalesce(p.startup_s, 600), 600)
      args               = try(coalesce(p.args, []), [])
      command            = try(p.command, null) != null ? p.command : (try(p.contract, "v1") == "none" ? try(coalesce(p.entrypoint, []), []) : [])
      allow_command      = try(coalesce(p.allow_command, false), false)
      allowed_env        = try(coalesce(p.allowed_env, []), [])
      allow_unlisted_env = try(coalesce(p.allow_unlisted_env, false), false)
      constants = merge(
        { for k, v in try(coalesce(p.constants, {}), {}) : k => tostring(v) if !contains(["AWS_REGION", "AWS_DEFAULT_REGION"], k) },
        try(p.marker, null) == null ? {} : { PAI_CATALOG = p.marker },
        try(p.run_contract, null) == null ? {} : { PAI_RUN_CONTRACT = p.run_contract },
      )
      env_defaults = { for k, v in try(coalesce(try(p.env_defaults, null), try(p.input_defaults, null), {}), {}) : k => tostring(v) }
      outputs_env  = try(p.outputs_env, null)
      contract     = try(p.contract, null)
      marker       = try(p.marker, null)
    }
  }
  profiles = merge(local.catalog_profiles, var.profiles)

  # The run-records bucket: the catalog jobs' run contract names it, and the job role must be allowed to write it.
  records_bucket    = var.records_bucket != null ? var.records_bucket : local.published_records_bucket
  records           = local.records_bucket == null ? null : { bucket = local.records_bucket, kms_key_arn = var.records_kms_key_arn }
  contract_profiles = { for id, p in local.catalog : id => p.run_contract if try(p.run_contract, null) != null && !contains(keys(var.profiles), id) }
  contract_records  = { for id, c in local.contract_profiles : id => try(tostring(jsondecode(c).records), "") }
  foreign_records = [
    for id, uri in local.contract_records : "${id} (${uri})"
    if local.records_bucket != null && !startswith(uri, "s3://${coalesce(local.records_bucket, "-")}/")
  ]

  # Everything that must be known before the front door can be planned; each entry says what to set or apply.
  input_problems = compact([
    length(local.edh_cluster_ids) > 0 ? "" : "No EDH cluster id: set edh_cluster_ids, or apply edh-on-aws/infra first (it publishes /${var.project_name}/edh/cluster-id).",
    length(local.missing_roles) == 0 ? "" : "No controller role for EDH cluster(s) ${join(", ", local.missing_roles)}: set edh_controller_role_arns = { \"<cluster_id>\" = \"<ControllerIAMRoleArn>\" }, or let edh-on-aws/infra publish /${var.project_name}/edh/controller-role-arn.",
    local.outputs_bucket != null ? "" : "No outputs bucket: set outputs_bucket, or deploy the Foundation (/${var.project_name}/checkpoints-bucket).",
    length(local.gpu_pools) > 0 ? "" : "No EDH node pool on ${var.cluster_name}: give a managed node group the label pai.edh/pool=<pool> in the cluster's own root (for Cosmos: eks_edh_node_groups), or set gpu_pools.",
    alltrue([for p in values(local.gpu_pools) : length(p.instance_types) > 0]) ? "" : "An EDH node pool has no instance types on its node groups (they come from a launch template): set gpu_pools explicitly.",
    length(local.profiles) > 0 ? "" : "No job profile: set profiles, or catalog_profiles_json from edh-on-aws/infra (terraform output -raw catalog_eks_profiles). Without a profile the front door would refuse every Job.",
    length(local.contract_profiles) == 0 || local.records_bucket != null ? "" : "No run-records bucket for the catalog profiles ${join(", ", sort(keys(local.contract_profiles)))}: apply edh-on-aws/infra with the job catalog (it publishes /${var.project_name}/edh/job-catalog), or set records_bucket. Without it their runs keep no records and no conflict check.",
    length(local.foreign_records) == 0 ? "" : "The run contract of ${join(", ", local.foreign_records)} writes records to another bucket than records_bucket ${coalesce(local.records_bucket, "-")}: use the catalog_eks_profiles output and the records bucket of the same edh-on-aws/infra.",
  ])
}

# Holder of the root's precondition. The module below is planned only when the inputs are complete, so an
# incomplete configuration fails with this one message instead of a cascade from the module.
resource "terraform_data" "inputs" {
  input = var.cluster_name

  lifecycle {
    precondition {
      condition     = length(local.input_problems) == 0
      error_message = join(" ", local.input_problems)
    }
  }
}

module "front_door" {
  source = "../modules/eks-front-door"
  count  = length(local.input_problems) == 0 ? 1 : 0

  cluster_name             = var.cluster_name
  project_name             = var.project_name
  environment              = var.environment
  name_prefix              = var.name_prefix
  edh_cluster_ids          = local.edh_cluster_ids
  edh_controller_role_arns = local.controller_role_arns
  namespace                = var.namespace
  gpu_pools                = local.gpu_pools
  profiles                 = local.profiles
  quota                    = var.quota
  limits                   = var.limits
  max_job_seconds          = var.max_job_seconds
  job_ttl_seconds          = var.job_ttl_seconds
  outputs                  = { bucket = local.outputs_bucket, prefix = var.outputs_prefix }
  s3_read_prefixes         = local.s3_read_prefixes
  records                  = local.records
  kms_key_arns             = var.kms_key_arns
  egress_except_cidrs      = var.egress_except_cidrs
  egress_allow_cidrs       = var.egress_allow_cidrs
  viewer_principal_arns    = var.viewer_principal_arns
  tags                     = var.tags
}
