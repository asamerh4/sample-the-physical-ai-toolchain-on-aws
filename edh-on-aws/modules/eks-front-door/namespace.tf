# The job namespace. Whoever may create Jobs in a namespace can run pods as any service account there and mount any
# Secret there, so this namespace holds nothing else: the job service account (pinned by the admission policies),
# the default service account, and no Secret, PVC or credential ConfigMap.

resource "kubernetes_namespace_v1" "jobs" {
  metadata {
    name = var.namespace
    labels = merge(local.k8s_labels, {
      # Pods must meet the baseline Pod Security standard; restricted is reported, so root images still run.
      "pod-security.kubernetes.io/enforce" = "baseline"
      "pod-security.kubernetes.io/warn"    = "restricted"
      "pod-security.kubernetes.io/audit"   = "restricted"
      "pai.edh/front-door"                 = "true"
    })
  }
  wait_for_default_service_account = true

  depends_on = [terraform_data.contract]
}

# No Kubernetes API token for anything that runs as the namespace's default service account.
resource "kubernetes_default_service_account_v1" "jobs" {
  metadata {
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  automount_service_account_token = false
}

# The identity of every EDH job pod: AWS credentials through EKS Pod Identity, no Kubernetes API token, no RBAC.
resource "kubernetes_service_account_v1" "job" {
  metadata {
    name      = local.service_account
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  automount_service_account_token = false
}
