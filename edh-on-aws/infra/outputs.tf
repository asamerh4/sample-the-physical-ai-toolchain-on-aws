# =============================================================================
# Outputs. None is sensitive and none holds a secret; several hold account-specific ids, so rendered files
# stay out of Git (./build is ignored).
# =============================================================================

output "edh_discovery" {
  description = "What discovery read from the EDH cluster (read only)."
  value = {
    cluster_id             = var.edh_cluster_id
    version                = local.edh_version
    region                 = var.aws_region
    vpc_id                 = local.edh_vpc_id
    vpc_created_by_edh     = local.edh_vpc_created_by_edh
    vpc_cidrs              = local.edh_vpc_cidrs
    private_subnets_by_az  = local.edh_private_subnets_by_az
    public_subnet_ids      = local.edh_public_subnet_ids
    nat_gateway_by_az      = local.edh_nat_by_az
    controller_role_name   = local.edh_controller_role_name
    controller_role_arn    = local.edh_controller_role_arn
    vdi_node_role_name     = local.edh_vdi_role_name
    vdi_security_group_id  = local.edh_vdi_sg_id
    portal_url             = local.edh_portal_url
    portal_certificate_arn = local.edh_portal_certificate_arn
    dcv_high_scale         = local.edh_high_scale
  }
}

output "pai_network" {
  description = "PAI subnets in the EDH VPC (edh_vpc) or the peering request (peered)."
  value = {
    topology           = var.edh_topology
    pai_secondary_cidr = local.pai_in_edh_vpc ? var.pai_secondary_cidr : null
    cidr_associated    = local.pai_cidr_associated
    planned_subnets    = local.pai_subnet_plan
    subnet_ids_by_az   = local.pai_subnet_ids_by_az
    route_table_ids    = local.pai_route_table_ids_by_az
    egress_nat_by_az   = local.pai_nat_by_az
    network_released   = local.release_enabled
    release_parameter  = local.pai_in_edh_vpc ? local.release_name : null
    peering_connection = try(aws_vpc_peering_connection.edh[0].id, null)
    foundation_tfvars  = local.pai_in_edh_vpc ? "network_mode = \"existing\"\nexisting_network_release_parameter = \"${local.release_name}\"" : null
  }
}

output "guardrail" {
  description = "The guardrail policy (deny only, unattached). The one-time setup attaches the current revision (bundle step OP-I1)."
  value = {
    policy_name            = local.guardrail_policy_name
    policy_arn             = local.guardrail_policy_arn
    revision               = local.guardrail_revision
    policy_sha256          = local.guardrail_sha256
    superseded_policy_arns = local.guardrail_superseded_policy_arns
    attach_to_roles        = local.guardrail_role_names
    recommended_roles      = local.guardrail_recommended_roles
    attached_to_controller = local.guardrail_attached_to_controller
  }
}

output "guardrail_policy_json" {
  description = "The guardrail policy document, for review before it is attached (bundle step OP-I1)."
  value       = local.guardrail_policy_json
}

output "desktop_ecr_policy" {
  description = "The read-only ECR pull policy for EDH's desktop role (unattached; null unless enable_desktop_containers). The one-time setup attaches it (bundle step OP-I3)."
  value = var.enable_desktop_containers ? {
    policy_name      = local.desktop_ecr_policy_name
    policy_arn       = local.desktop_ecr_policy_arn
    revision         = local.desktop_ecr_policy_revision
    policy_sha256    = sha256(local.desktop_ecr_policy_json)
    repository_scope = "repository/${local.desktop_ecr_prefix}/*"
    attach_to_role   = local.edh_vdi_role_name
    step_id          = "OP-I3"
  } : null
}

output "capacity_reservations" {
  description = "Capacity reservations for reserved desktops, created here or listed in existing_capacity_reservation_ids; each carries pai:protected=true and pai:capacity-use=edh-desktops."
  value       = local.capacity_reservations_for_bundle
}

output "reserved_desktop_settings" {
  description = "edh.reserved settings for the CLI, one per reservation created here (paste one into the edh block of config.json, or keep it in a local copy)."
  value       = local.reserved_desktop_settings
}

output "budget_names" {
  description = "Budgets created here. The one-time setup links the desktop project to the desktop budget (bundle step OP-C4.1)."
  value = {
    desktops = aws_budgets_budget.desktops.name
    training = try(aws_budgets_budget.training[0].name, null)
  }
}

output "operator_bundle_json" {
  description = "The one-time setup: the bundle of steps on the EDH side (pai-edh-operator-bundle/1)."
  value       = local.bundle_json
}

output "operator_bundle_markdown" {
  description = "The runbook of the one-time setup, rendered from the bundle."
  value       = local.bundle_markdown
}

output "operator_tfvars_json" {
  description = "Inputs of edh-on-aws/operator, the Terraform root for the AWS steps of the one-time setup (save as bundle.auto.tfvars.json there)."
  value       = local.operator_tfvars_json
}

output "operator_bundle_digest" {
  description = "sha256 digest of the bundle content; edh-on-aws/operator echoes the digest it applied."
  value       = local.bundle_digest
}

output "operator_bundle_revision" {
  description = "Revision of the bundle."
  value       = local.bundle_revision
}

output "operator_bundle_files" {
  description = "Where this apply wrote the bundle (null when write_bundle_files is false)."
  value = var.write_bundle_files ? {
    json     = local_file.bundle_json[0].filename
    markdown = local_file.bundle_markdown[0].filename
    tfvars   = local_file.operator_tfvars[0].filename
  } : null
}

output "cli_settings" {
  description = "Values for the pai CLI: environment variables to export (endpoints and ids stay out of the committed config.json) and the next commands."
  value = {
    environment = {
      PAI_EDH_CLUSTER  = var.edh_cluster_id
      PAI_EDH_ENDPOINT = local.edh_portal_url
    }
    region                 = var.aws_region
    portal_certificate_arn = local.edh_portal_certificate_arn
    tls_pin_command        = local.edh_portal_certificate_arn == null ? null : "pai edh admin tls-pin --from-acm ${local.edh_portal_certificate_arn}"
    reserved               = local.reserved_desktop_settings
    next_steps = [
      "Apply the one-time setup in ${local.bundle_dir}/${local.bundle_basename}.bundle.md once, with admin rights on the EDH side (or hand the three bundle files to whoever has them).",
      "Apply this root again after OP-N1 (PAI subnets) and after OP-I1 (network release).",
      "Check the setup: pai edh admin bundle verify --aws",
      "Each team once: pai edh init --cluster-id ${var.edh_cluster_id}; each engineer: pai edh login --user <user>",
    ]
  }
}
