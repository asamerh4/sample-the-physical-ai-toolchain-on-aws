# Warnings about the cluster around the front door. They never stop an apply: each names what the cluster's own root
# (or an administrator) has to change. Reads only.

check "pod_identity_agent_installed" {
  data "aws_eks_addon" "pod_identity" {
    cluster_name = var.cluster_name
    addon_name   = "eks-pod-identity-agent"
  }

  assert {
    condition     = data.aws_eks_addon.pod_identity.addon_version != ""
    error_message = "The eks-pod-identity-agent add-on is missing on ${var.cluster_name}: EDH jobs would get no AWS credentials. Add it in the cluster's own root."
  }
}

check "network_policy_enforced" {
  data "aws_eks_addon" "vpc_cni" {
    cluster_name = var.cluster_name
    addon_name   = "vpc-cni"
  }

  assert {
    condition     = tostring(try(jsondecode(data.aws_eks_addon.vpc_cni.configuration_values).enableNetworkPolicy, false)) == "true"
    error_message = "The VPC CNI of ${var.cluster_name} does not enforce network policies (enableNetworkPolicy is not \"true\"), so the egress limits of EDH jobs are not enforced. Turn it on in the cluster's own root."
  }
}

# EDH's controller role must have no other way into the cluster than its access entry.
check "aws_auth_does_not_map_edh" {
  data "kubernetes_config_map_v1" "aws_auth" {
    metadata {
      name      = "aws-auth"
      namespace = "kube-system"
    }
  }

  assert {
    condition = alltrue([
      for arn in var.edh_controller_role_arns :
      !strcontains(try(data.kubernetes_config_map_v1.aws_auth.data.mapRoles, ""), element(split("/", arn), length(split("/", arn)) - 1))
    ])
    error_message = "The aws-auth ConfigMap maps an EDH controller role: remove that mapping (or use authentication mode API), so EDH's only rights are the job namespace's."
  }
}

# The groups of the front door are bound in the job namespace only (group squatting and stray bindings).
check "edh_groups_bound_only_in_the_namespace" {
  data "kubernetes_resources" "cluster_role_bindings" {
    api_version = "rbac.authorization.k8s.io/v1"
    kind        = "ClusterRoleBinding"
  }

  assert {
    condition = length([
      for b in coalesce(try(data.kubernetes_resources.cluster_role_bindings.objects, null), []) : b
      if anytrue([for s in coalesce(try(b.subjects, null), []) : try(s.kind, "") == "Group" && contains([local.submitter_group, local.viewer_group], try(s.name, ""))])
    ]) == 0
    error_message = "A ClusterRoleBinding binds ${local.submitter_group} or ${local.viewer_group}: EDH's identity would reach beyond the namespace ${var.namespace}. Remove that binding."
  }
}

check "edh_groups_not_bound_in_other_namespaces" {
  data "kubernetes_resources" "role_bindings" {
    api_version = "rbac.authorization.k8s.io/v1"
    kind        = "RoleBinding"
  }

  assert {
    condition = length([
      for b in coalesce(try(data.kubernetes_resources.role_bindings.objects, null), []) : b
      if try(b.metadata.namespace, "") != var.namespace &&
      anytrue([for s in coalesce(try(b.subjects, null), []) : try(s.kind, "") == "Group" && contains([local.submitter_group, local.viewer_group], try(s.name, ""))])
    ]) == 0
    error_message = "A RoleBinding outside ${var.namespace} binds ${local.submitter_group} or ${local.viewer_group}: remove it."
  }
}
