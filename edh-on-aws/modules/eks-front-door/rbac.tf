# Least privilege for EDH's identity: exactly the calls EDH 26.11.0 makes (create, read, list and delete Jobs; list
# the pods of a Job), in the job namespace only. No ClusterRole, no access policy, no Secrets, no exec, no logs.

resource "kubernetes_role_v1" "submitter" {
  metadata {
    name      = "pai-edh-submitter"
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }

  rule {
    api_groups = ["batch"]
    resources  = ["jobs"]
    verbs      = ["create", "delete", "get", "list"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["list"]
  }
}

resource "kubernetes_role_binding_v1" "submitter" {
  metadata {
    name      = local.submitter_group
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.submitter.metadata[0].name
  }
  subject {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Group"
    name      = local.submitter_group
  }
}

# Optional read access for engineers with their own AWS identity (kubectl get, describe, logs in this namespace).
resource "kubernetes_role_v1" "viewer" {
  count = length(var.viewer_principal_arns) > 0 ? 1 : 0

  metadata {
    name      = "pai-edh-viewer"
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }

  rule {
    api_groups = ["batch"]
    resources  = ["jobs"]
    verbs      = ["get", "list", "watch"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods", "pods/log", "events"]
    verbs      = ["get", "list", "watch"]
  }
}

resource "kubernetes_role_binding_v1" "viewer" {
  count = length(var.viewer_principal_arns) > 0 ? 1 : 0

  metadata {
    name      = local.viewer_group
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.viewer[0].metadata[0].name
  }
  subject {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Group"
    name      = local.viewer_group
  }
}
