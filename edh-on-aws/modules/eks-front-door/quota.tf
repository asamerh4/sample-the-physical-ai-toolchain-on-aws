# Spend and capacity bounds of the job namespace. The GPU quota is the kill switch: with quota.gpus = 0 no new EDH
# job pod is admitted (running pods keep running until their deadline).

resource "kubernetes_resource_quota_v1" "jobs" {
  metadata {
    name      = "pai-edh-jobs"
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  spec {
    hard = {
      "requests.nvidia.com/gpu" = tostring(local.quota.gpus)
      "requests.cpu"            = tostring(local.quota.cpu)
      "limits.cpu"              = tostring(local.quota.cpu)
      "requests.memory"         = "${local.quota.memory_gib}Gi"
      "limits.memory"           = "${local.quota.memory_gib}Gi"
      "count/jobs.batch"        = tostring(local.quota.jobs)
      "pods"                    = tostring(local.quota.pods)
    }
  }
}

# Per-container bounds. Kubernetes gives a resource that has a maximum but no default that maximum as its default
# limit and request, so the defaults are stated here (the plan stays clean). EDH's Jobs get their real shape from the
# job-shape policy, which the guard enforces (the GPU limit must equal the profile's); containers without scratch get
# the default ephemeral-storage request and limit.
resource "kubernetes_limit_range_v1" "jobs" {
  metadata {
    name      = "pai-edh-jobs"
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  spec {
    limit {
      type = "Container"
      max = {
        "cpu"               = tostring(local.max_cpu)
        "memory"            = "${local.max_memory_gib}Gi"
        "nvidia.com/gpu"    = tostring(local.max_gpus_per_node)
        "ephemeral-storage" = "${local.max_scratch_gib}Gi"
      }
      default = {
        "cpu"               = tostring(local.max_cpu)
        "memory"            = "${local.max_memory_gib}Gi"
        "nvidia.com/gpu"    = tostring(local.max_gpus_per_node)
        "ephemeral-storage" = "${var.default_ephemeral_storage_gib}Gi"
      }
      default_request = {
        "cpu"               = tostring(local.max_cpu)
        "memory"            = "${local.max_memory_gib}Gi"
        "nvidia.com/gpu"    = tostring(local.max_gpus_per_node)
        "ephemeral-storage" = "${var.default_ephemeral_storage_gib}Gi"
      }
    }
  }
}

# Below every PAI workload (priority 0) and never preempting it; above the Cluster Autoscaler's cutoff for expendable
# pods (-10), so a pending EDH job still makes the EDH pool scale up from zero.
resource "kubernetes_priority_class_v1" "jobs" {
  metadata {
    name   = local.priority_class
    labels = local.k8s_labels
  }
  value             = var.priority_value
  preemption_policy = "Never"
  global_default    = false
  description       = "EDH jobs of the PAI EKS front door: low priority, never preempt."
}
