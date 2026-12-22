# /<project_name>/edh/eks/<cluster_name>: what the front door offers, written last with ready = true. The cluster's own
# root reads it before it sets EDH's visibility tag (no tag without a ready front door for the same EDH cluster ids);
# `pai edh init` writes the team's edh.eks settings from it, and the doctor compares it with the cluster. Non-secret
# values only.

locals {
  metadata = {
    schema             = "pai-edh-eks/1"
    cluster            = var.cluster_name
    kubernetes_version = local.cluster.version
    engine             = "native"
    namespace          = var.namespace
    submitter_group    = local.submitter_group
    viewer_group       = length(var.viewer_principal_arns) > 0 ? local.viewer_group : null
    service_account    = local.service_account
    priority_class     = local.priority_class
    edh_cluster_ids    = sort(var.edh_cluster_ids)
    job_role_arn       = aws_iam_role.job.arn
    policies           = { mutating = "pai-edh-job-shape", validating = "pai-edh-job-guard" }
    pools = {
      for k, p in var.gpu_pools : k => {
        instance_types = sort(p.instance_types)
        gpus_per_node  = local.pool_gpus[k]
        max_nodes      = p.max_nodes
      }
    }
    limits = {
      max_cpu         = local.max_cpu
      max_memory_gib  = local.max_memory_gib
      max_job_seconds = var.max_job_seconds
      job_ttl_seconds = var.job_ttl_seconds
    }
    quota   = local.quota
    outputs = { bucket = var.outputs.bucket, prefix = var.outputs.prefix }
    # The catalog's run-records bucket the job role writes (null: no records, so catalog runs degrade).
    records_bucket = var.records == null ? null : var.records.bucket
    profiles = {
      for id, p in module.job_shape.profiles : id => {
        image              = p.image
        tag_uri            = p.tag_uri
        gpus               = p.gpus
        cpu                = var.profiles[id].cpu
        memory_gib         = var.profiles[id].memory_gib
        pool               = p.pool
        max_runtime_s      = p.max_runtime_s
        default_runtime_s  = p.default_runtime_s
        allowed_env        = p.allowed_env
        allow_command      = p.allow_command
        allow_unlisted_env = var.profiles[id].allow_unlisted_env
        contract           = var.profiles[id].contract
        marker             = var.profiles[id].marker
        write_prefix       = local.write_prefixes[id]
      }
    }
    # Job logs are not shipped by this module; read them with kubectl logs (viewer_principal_arns) or the job's
    # own records.
    log_group = null
    ready     = true
  }
}

resource "aws_ssm_parameter" "front_door" {
  name        = "/${var.project_name}/edh/eks/${var.cluster_name}"
  description = "EKS front door for EDH on ${var.cluster_name} (edh-on-aws/eks): namespace, pools, limits and job profiles."
  type        = "String"
  # Intelligent-Tiering moves a large profile list to the advanced tier (8 KB) instead of failing at 4 KB.
  tier  = "Intelligent-Tiering"
  value = jsonencode(local.metadata)
  tags  = local.tags

  depends_on = [aws_eks_access_entry.edh_controller, aws_eks_access_entry.viewer]

  lifecycle {
    precondition {
      condition     = length(jsonencode(local.metadata)) <= 8192
      error_message = "The front door's metadata is larger than 8 KB, the limit of a parameter: offer fewer profiles on this cluster."
    }
  }
}
