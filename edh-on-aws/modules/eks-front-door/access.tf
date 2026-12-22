# EKS access for EDH's controller role. Type STANDARD with one Kubernetes group and deliberately NO access policy
# (there is no aws_eks_access_policy_association in this module): the role's only rights in the cluster are the
# namespace Role of rbac.tf. The username stays EKS's default, which keeps the session name for the audit log.
#
# The entries are created last, after every other object of the front door, so EDH gets into the cluster only once
# the namespace is complete; on destroy they are removed first.

resource "aws_eks_access_entry" "edh_controller" {
  for_each = toset(var.edh_controller_role_arns)

  cluster_name      = var.cluster_name
  principal_arn     = each.value
  type              = "STANDARD"
  kubernetes_groups = [local.submitter_group]
  tags              = local.tags

  depends_on = [
    kubernetes_role_binding_v1.submitter,
    kubernetes_resource_quota_v1.jobs,
    kubernetes_limit_range_v1.jobs,
    kubernetes_network_policy_v1.jobs,
    kubernetes_default_service_account_v1.jobs,
    kubernetes_manifest.job_shape_binding,
    aws_eks_pod_identity_association.job,
    aws_iam_role_policy.job,
  ]
}

# Optional read-only access entries for engineers' own roles.
resource "aws_eks_access_entry" "viewer" {
  for_each = toset(var.viewer_principal_arns)

  cluster_name      = var.cluster_name
  principal_arn     = each.value
  type              = "STANDARD"
  kubernetes_groups = [local.viewer_group]
  tags              = local.tags

  depends_on = [kubernetes_role_binding_v1.viewer]
}
