# =============================================================================
# PAI-owned parameters under /<project_name>/edh/ (non-secret configuration only; never under /edh/).
#
# network-release is the guardrail gate. It holds {vpc_id, private_subnet_ids} of the PAI subnets in the
# EDH VPC, and the Foundation publishes the EDH VPC to PAI's components only from it. It is written only
# when the PAI subnets exist and the current guardrail revision is attached to EDH's controller role (bundle
# step OP-I1), so no PAI compute is placed in the EDH VPC before the guardrail protects it. Once written, it
# stays while its value is unchanged; a change of the released subnets needs the guardrail again.
# =============================================================================

locals {
  pai_edh_parameter_prefix = "/${var.project_name}/edh"

  release_name = "${local.pai_edh_parameter_prefix}/network-release"
  release_live = lookup(local.pai_edh_published, "network-release", null)
  release_value = jsonencode({
    vpc_id             = local.edh_vpc_id
    private_subnet_ids = local.pai_private_subnet_ids
  })
  # Known at plan time: the count below must not depend on ids that are created in the same apply.
  release_enabled = (
    local.pai_in_edh_vpc && var.release_pai_network && length(local.pai_subnets_active) > 0 &&
    (local.guardrail_attached_to_controller || local.release_live != null)
  )

  # PAI-owned copies of what edh-on-aws/eks and the cluster roots need, so that only this root reads EDH's tree.
  pai_edh_parameters = merge(
    {
      "cluster-id"      = var.edh_cluster_id
      "topology"        = var.edh_topology
      "portal-url"      = coalesce(local.edh_portal_url, "unknown")
      "version"         = coalesce(local.edh_version, "unknown")
      "desktop-project" = var.desktop_project
      "vdi-sg-id"       = coalesce(local.edh_vdi_sg_id, "unknown")
    },
    local.edh_controller_role_arn == null ? {} : { "controller-role-arn" = local.edh_controller_role_arn },
    lookup(local.edh_cfg, "ControllerSecurityGroup", "") == "" ? {} : { "controller-sg-id" = local.edh_cfg["ControllerSecurityGroup"] },
  )
}

resource "aws_ssm_parameter" "edh" {
  for_each = local.pai_edh_parameters

  name        = "${local.pai_edh_parameter_prefix}/${each.key}"
  description = "EDH integration (edh-on-aws/infra): ${each.key}."
  type        = "String"
  value       = each.value
  tags        = local.common_tags

  depends_on = [terraform_data.edh_contract]
}

resource "aws_ssm_parameter" "bundle_digest" {
  name        = "${local.pai_edh_parameter_prefix}/bundle-digest"
  description = "Digest of the current one-time setup bundle (pai-edh-operator-bundle/1)."
  type        = "String"
  value       = local.bundle_digest
  tags        = local.common_tags
}

resource "aws_ssm_parameter" "bundle_revision" {
  name        = "${local.pai_edh_parameter_prefix}/bundle-revision"
  description = "Revision of the current one-time setup bundle."
  type        = "String"
  value       = tostring(local.bundle_revision)
  tags        = local.common_tags
}

resource "aws_ssm_parameter" "network_release" {
  count = local.release_enabled ? 1 : 0

  name        = local.release_name
  description = "PAI subnets in the EDH VPC, released to the Foundation after the guardrail was attached (bundle step OP-I1)."
  type        = "String"
  value       = local.release_value
  tags        = local.common_tags

  lifecycle {
    precondition {
      # The gate fires again whenever the released network would change.
      condition     = local.guardrail_attached_to_controller || local.release_live == local.release_value
      error_message = "Bundle step OP-I1 is not verified: ${local.guardrail_policy_name} is not attached to ${coalesce(local.edh_controller_role_name, "the EDH controller role")}, so the changed PAI network is not released. Attach it (one-time setup step OP-I1, admin rights on EDH's roles), then apply again."
    }
  }
}
