# The job-shape policies (rendered by ./job-shape). The guard and its binding are created before the mutating
# policy, so a partly applied front door refuses EDH's Jobs instead of running them unshaped. Both are cluster-scoped
# objects that act only on Job creation in the job namespace.

resource "kubernetes_manifest" "guard" {
  manifest   = module.job_shape.validating_policy
  depends_on = [terraform_data.contract, kubernetes_namespace_v1.jobs]
}

resource "kubernetes_manifest" "guard_binding" {
  manifest   = module.job_shape.validating_binding
  depends_on = [kubernetes_manifest.guard]
}

resource "kubernetes_manifest" "job_shape" {
  manifest = module.job_shape.mutating_policy
  depends_on = [
    kubernetes_manifest.guard_binding,
    kubernetes_priority_class_v1.jobs,
    kubernetes_service_account_v1.job,
  ]
}

resource "kubernetes_manifest" "job_shape_binding" {
  manifest   = module.job_shape.mutating_binding
  depends_on = [kubernetes_manifest.job_shape]
}
