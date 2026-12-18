# =============================================================================
# The one-time setup (bundle schema pai-edh-operator-bundle/1).
#
# PAI's Terraform never changes anything that EDH owns. Every change PAI needs on the EDH side is a numbered
# step of this bundle, applied ONCE by whoever installs EDH and PAI in the account, with admin rights. There is
# no ongoing operator role: after the setup, users create and run their desktops themselves on EDH's default
# Ubuntu 24.04 stack; PAI images and stacks are an optional speed-up. Every step has a stable id, an owner, the
# exact commands, a verification and a rollback:
#   OP-N*  network; OP-N10 is the VPC Block Public Access exclusion of EDH's internet-facing subnets
#   OP-P*  peering (peered topology)
#   OP-I*  IAM attachments to EDH roles; OP-I1.1 is the policy simulation of the guardrail's reservation rules;
#          OP-I3 (optional) the read-only ECR policy for EDH's desktop role
#   OP-C*  EDH configuration (desktop project and budget, users, overlays; optional: PAI images and stacks)
#   OP-A*  account administrator          OP-T*  teardown (reverse order)          OP-U*  EDH blue/green upgrades
# Owners: "EDH administrator" steps need admin rights on the EDH cluster or on its AWS resources; "PAI
# administrator" steps run PAI's own Terraform or read-only checks. A step is required, recommended or optional
# (optional = true: nothing else depends on it).
#
# Deterministic: the same inputs and the same discovered state give the same bytes and the same digest (no
# time stamps). The digest is sha256 over jsonencode() of {edh, inputs, pai, steps, teardown, upgrade}, which
# sorts object keys; `pai edh admin bundle verify` recomputes it. The revision goes up by one whenever the
# digest changes (or set bundle_revision).
#
# Every apply writes three files into ./build (ignored by Git; they hold account-specific ids):
#   <prefix>-<cluster_id>.bundle.md             the runbook of the one-time setup
#   <prefix>-<cluster_id>.bundle.json           the machine-readable steps (pai edh admin bundle verify)
#   <prefix>-<cluster_id>.operator.tfvars.json  the inputs of ../operator, the Terraform root for the AWS steps on
#                                               the EDH side
# `pai edh admin bundle render` writes the same files from `terraform output`.
#
# No secrets: no tokens, passwords or keys. EDH configuration steps use the EDH admin portal or `pai edh`
# commands run with an EDH administrator's own short-lived token.
# =============================================================================

locals {
  bundle_schema   = "pai-edh-operator-bundle/1"
  bundle_dir      = var.bundle_output_dir != null ? var.bundle_output_dir : "${path.module}/build"
  bundle_basename = "${local.prefix}-${var.edh_cluster_id}"

  # Values used in commands. Placeholders only appear while discovery is incomplete (the plan then fails).
  b_region   = var.aws_region
  b_vpc      = coalesce(local.edh_vpc_id, "<edh-vpc-id>")
  b_cidr     = coalesce(var.pai_secondary_cidr, "<pai-secondary-cidr>")
  b_ctrl     = coalesce(local.edh_controller_role_name, "<edh-controller-role>")
  b_ctrl_arn = coalesce(local.edh_controller_role_arn, "<edh-controller-role-arn>")
  b_rtbs     = length(local.pai_route_table_ids_by_az) > 0 ? join(" ", [for az in sort(keys(local.pai_route_table_ids_by_az)) : local.pai_route_table_ids_by_az[az]]) : "<pai-route-table-ids>"

  # OP-I1.1: IAM policy simulation of the guardrail's reservation rules. The simulator takes the reservation's tags
  # from the context entries, so a synthetic reservation ARN of this account and Region stands for every one.
  b_cr_arn        = "arn:${local.partition}:ec2:${local.b_region}:${local.account_id}:capacity-reservation/*"
  b_ctx_protected = "ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=${local.desktop_reservation_tags["pai:protected"]},ContextKeyType=string"
  b_ctx_desktops  = "ContextKeyName=aws:ResourceTag/pai:capacity-use,ContextKeyValues=${local.desktop_reservation_tags["pai:capacity-use"]},ContextKeyType=string"
  # What EDH must never do to a desktop reservation, exemption or not.
  desktop_reservation_change_actions = ["ec2:CancelCapacityReservation", "ec2:ModifyCapacityReservation", "ec2:CreateTags", "ec2:DeleteTags"]

  # --- EDH roles that should carry the guardrail ---

  # EDH roles with fixed names and account-wide EC2, capacity or Auto Scaling rights (desktop placement,
  # capacity execution, pool reconciliation), plus any the PAI administrator names. Recommended, not required.
  guardrail_recommended_roles = sort(distinct(concat(
    [for n in data.aws_iam_roles.edh_capacity.names : n if n != local.edh_controller_role_name],
    [for n in var.guardrail_extra_role_names : n if n != local.edh_controller_role_name],
  )))

  # --- Policy attachments of the one-time setup (OP-I1 to OP-I4) ---

  bfd_submit_policy_arn = try(aws_iam_policy.batch_front_door_submit[0].arn, null)
  b_vdi                 = coalesce(local.edh_vdi_role_name, "<edh-vdi-node-role>")

  policy_attachments = concat(
    [
      for role in compact(concat([local.edh_controller_role_name], local.guardrail_recommended_roles)) : {
        step_id                = "OP-I1"
        role_name              = role
        policy_arn             = local.guardrail_policy_arn
        policy_sha256          = local.guardrail_sha256
        required               = role == local.edh_controller_role_name
        superseded_policy_arns = local.guardrail_superseded_policy_arns
      }
    ],
    var.enable_batch_front_door && local.bfd_submit_policy_arn != null && local.edh_controller_role_name != null ? [
      {
        step_id                = "OP-I2"
        role_name              = local.edh_controller_role_name
        policy_arn             = local.bfd_submit_policy_arn
        policy_sha256          = sha256(local.batch_front_door_submit_policy_json)
        required               = true
        superseded_policy_arns = []
      }
    ] : [],
    var.enable_desktop_containers && local.edh_vdi_role_name != null ? [
      {
        step_id                = "OP-I3"
        role_name              = local.edh_vdi_role_name
        policy_arn             = local.desktop_ecr_policy_arn
        policy_sha256          = sha256(local.desktop_ecr_policy_json)
        required               = true
        superseded_policy_arns = []
      }
    ] : [],
    # PAI desktop software: the desktops read the settings parameter and the runtime library with EDH's desktop role.
    local.dsw_enabled && local.edh_vdi_role_name != null ? [
      {
        step_id                = "OP-I3"
        role_name              = local.edh_vdi_role_name
        policy_arn             = local.dsw_read_policy_arn
        policy_sha256          = sha256(local.dsw_read_policy_json)
        required               = true
        superseded_policy_arns = local.dsw_read_superseded_policy_arns
      }
    ] : [],
    # Optional: `pai edh runs` on desktops without IAM Identity Center reads the run records with EDH's desktop role.
    local.catalog_active && local.edh_vdi_role_name != null ? [
      {
        step_id                = "OP-I4"
        role_name              = local.edh_vdi_role_name
        policy_arn             = local.runs_read_policy_arn
        policy_sha256          = sha256(local.runs_read_policy_json)
        required               = false
        superseded_policy_arns = []
      }
    ] : []
  )
  b_op_i3 = [for a in local.policy_attachments : a if a.step_id == "OP-I3"]

  # --- EDH catalog values (OP-C2 to OP-C4) ---
  # Users create desktops on EDH's own default Ubuntu 24.04 (x86_64) stack, which the one-time setup attaches to
  # the desktop project (OP-C4.1). The PAI profiles and stacks below are the optional speed-up of baked images.

  edh_base_stack       = "EDH's default Ubuntu 24.04 (x86_64) software stack"
  main_profile_types   = distinct(concat(var.desktop_instance_types, local.reserved_instance_types))
  extra_reserved_types = [for t in local.reserved_instance_types : t if !contains(var.desktop_instance_types, t)]
  edh_private_csv      = join(",", local.edh_private_subnet_ids)
  ami_candidate        = lookup(var.stack_ami_ids, "candidate", null)
  ami_promoted         = lookup(var.stack_ami_ids, "promoted", null)

  catalog = {
    groups = ["pai-users", "pai-viewers", "pai-image-owners"]
    profiles = [
      { profile_name = "pai-gpu", pattern_allowed_instance_types = join(",", local.main_profile_types), allowed_subnet_ids = local.edh_private_csv, max_root_size = 1000, description = "PAI GPU desktops, one NVIDIA GPU" },
      { profile_name = "pai-gpu-lite", pattern_allowed_instance_types = join(",", var.lite_instance_types), allowed_subnet_ids = local.edh_private_csv, max_root_size = 1000, description = "PAI lite desktops, one GPU" },
      { profile_name = "pai-gpu-candidate", pattern_allowed_instance_types = join(",", distinct(concat(local.main_profile_types, var.lite_instance_types))), allowed_subnet_ids = local.edh_private_csv, max_root_size = 1000, description = "PAI image bake and candidate tests only" },
    ]
    stacks = [
      { stack_name = "pai-isaacsim6-candidate", ami_id = local.ami_candidate, base_os = "ubuntu2404", root_size = 512, profile = "pai-gpu-candidate", share_scope = "none", projects = ["pai-image-bake"] },
      { stack_name = "pai-isaacsim6", ami_id = local.ami_promoted, base_os = "ubuntu2404", root_size = 512, profile = "pai-gpu", share_scope = "project", projects = [var.desktop_project] },
      { stack_name = "pai-isaacsim6-lite", ami_id = local.ami_promoted, base_os = "ubuntu2404", root_size = 512, profile = "pai-gpu-lite", share_scope = "project", projects = [var.desktop_project] },
    ]
    projects = [
      { project_name = var.desktop_project, allowed_groups = ["pai-users"], aws_budget = local.desktop_budget_name, optional = false, description = "PAI GPU desktops" },
      { project_name = "pai-review", allowed_groups = ["pai-users", "pai-viewers"], aws_budget = null, optional = true, description = "PAI shared review sessions" },
      { project_name = "pai-image-bake", allowed_groups = ["pai-image-owners"], aws_budget = null, optional = true, description = "PAI image bake and candidate tests" },
    ]
  }

  # OP-N10: the chosen subnets, or (none chosen) EDH's public subnets as candidates for internet access.
  bpa_exclusions = length(var.vpc_bpa_subnet_exclusions) > 0 ? [
    for id in sort(keys(var.vpc_bpa_subnet_exclusions)) : { subnet_id = id, mode = var.vpc_bpa_subnet_exclusions[id] }
  ] : [for id in sort(local.edh_public_subnet_ids) : { subnet_id = id, mode = "allow-bidirectional" }]

  batch_overlay_name  = "/edh/${var.edh_cluster_id}/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers"
  batch_overlay_value = jsonencode(var.batch_allowed_users)

  # --- Bundle sections ---

  bundle_pai = {
    project_name = var.project_name
    environment  = var.environment
    prefix       = local.prefix
    region       = var.aws_region
    account_id   = local.account_id
  }

  bundle_edh = {
    cluster_id           = var.edh_cluster_id
    version              = local.edh_version
    vpc_id               = local.edh_vpc_id
    vpc_created_by_edh   = local.edh_vpc_created_by_edh
    topology             = var.edh_topology
    controller_role_name = local.edh_controller_role_name
    controller_role_arn  = local.edh_controller_role_arn
    portal_url           = local.edh_portal_url
    portal_certificate   = local.edh_portal_certificate_arn
    private_subnets      = [for az in local.edh_azs : { az = az, az_id = lookup(local.az_id_by_name, az, null), subnet_ids = local.edh_private_subnets_by_az[az] }]
    public_subnet_ids    = local.edh_public_subnet_ids
    private_route_tables = local.edh_private_route_table_ids
  }

  bundle_inputs = {
    pai_secondary_cidr = local.pai_in_edh_vpc ? var.pai_secondary_cidr : null
    pai_subnets = [
      for az in sort(keys(local.pai_subnet_plan)) : {
        az             = az
        az_id          = local.pai_subnet_plan[az].az_id
        cidr           = local.pai_subnet_plan[az].cidr
        name           = local.pai_subnet_plan[az].name
        subnet_id      = lookup(local.pai_subnet_ids_by_az, az, null)
        route_table_id = lookup(local.pai_route_table_ids_by_az, az, null)
      }
    ]
    egress = {
      mode                 = "existing_nat"
      nat_gateway_id_by_az = local.pai_nat_by_az
    }
    tags               = local.pai_subnet_tags
    policy_attachments = local.policy_attachments
    policy_documents = merge(
      { guardrail = local.guardrail_policy_json },
      var.enable_batch_front_door ? { batch_submit = local.batch_front_door_submit_policy_json } : {},
      var.enable_desktop_containers ? { desktop_ecr_read = local.desktop_ecr_policy_json } : {},
      local.dsw_enabled ? { desktop_software_read = local.dsw_read_policy_json, desktop_software_user = local.dsw_user_policy_json } : {},
      local.dsw_image_policy_enabled ? { desktop_image = local.dsw_image_policy_json } : {},
      local.catalog_active ? { runs_read = local.runs_read_policy_json } : {}
    )
    s3_endpoint = {
      requested       = local.pai_in_edh_vpc && var.request_s3_gateway_endpoint
      existing_id     = var.existing_s3_gateway_endpoint_id
      route_table_ids = [for az in sort(keys(local.pai_route_table_ids_by_az)) : local.pai_route_table_ids_by_az[az]]
    }
    clients_prefix_list = {
      id      = local.clients_prefix_list_id
      name    = "${var.edh_cluster_id}-Clients-IP_V4"
      entries = var.edh_clients_prefix_list_entries
    }
    edh_trust_prefix_lists = sort([for id, pl in data.aws_ec2_managed_prefix_list.edh_vpc_trust : "${pl.name}=${id}"])
    peering = local.pai_in_edh_vpc ? null : {
      connection_id       = try(aws_vpc_peering_connection.edh[0].id, null)
      pai_vpc_id          = local.pai_foundation_vpc_id
      pai_vpc_cidrs       = local.pai_vpc_cidrs
      edh_route_table_ids = local.edh_private_route_table_ids
    }
    capacity_reservations = local.capacity_reservations_for_bundle
    vpc_block_public_access = {
      subnet_exclusions    = [for id in sort(keys(var.vpc_bpa_subnet_exclusions)) : { subnet_id = id, mode = var.vpc_bpa_subnet_exclusions[id] }]
      candidate_subnet_ids = sort(local.edh_public_subnet_ids)
    }
    feature_flag_overlays = var.enable_batch_front_door && length(var.batch_allowed_users) > 0 ? [{ name = local.batch_overlay_name, value = local.batch_overlay_value }] : []
    catalog               = local.catalog
    budgets               = { desktops = local.desktop_budget_name, training = var.training_budget_limit_usd == null ? null : local.training_budget_name }
  }

  step_defaults = {
    phase                 = "edh_config"
    owner                 = "EDH administrator"
    applicable            = true
    required              = true
    optional              = false
    pending_inputs        = []
    requires              = []
    title                 = ""
    why                   = ""
    cli                   = []
    ui                    = []
    rest                  = []
    operator_root_address = null
    verify                = { terraform_check = null, doctor = null, commands = [] }
    rollback              = []
    notes                 = []
    requires_pai_state    = []
  }

  pending_c32 = local.ami_candidate == null ? ["stack_ami_ids.candidate (AMI from the image bake, OP-C7)"] : []
  pending_c33 = local.ami_promoted == null ? ["stack_ami_ids.promoted (the candidate AMI after its tests pass)"] : []

  pending_routes  = length(local.pai_route_table_ids_by_az) > 0 ? [] : ["PAI route tables (created by the first apply after OP-N1)"]
  pending_peering = try(aws_vpc_peering_connection.edh[0].id, null) == null ? ["the peering request (created by the next apply of edh-on-aws/infra)"] : []
  b_pcx           = coalesce(try(aws_vpc_peering_connection.edh[0].id, null), "<pcx-id>")
  b_pl_clients    = coalesce(local.clients_prefix_list_id, "<clients-prefix-list-id>")
  b_pl_version    = "\"$(aws ec2 describe-managed-prefix-lists --region ${local.b_region} --prefix-list-ids ${local.b_pl_clients} --query 'PrefixLists[0].Version' --output text)\""
  b_cert          = coalesce(local.edh_portal_certificate_arn, "<certificate ARN of the portal's HTTPS listener>")

  bundle_steps = [
    # ---------------------------------------------------------------- network
    merge(local.step_defaults, {
      id                    = "OP-N1"
      phase                 = "network"
      applicable            = local.pai_in_edh_vpc
      required              = local.pai_in_edh_vpc
      title                 = "Associate the PAI secondary CIDR ${local.b_cidr} with the EDH VPC"
      why                   = "PAI's private subnets are carved from this CIDR. Associated after the EDH install, it is in no EDH trusted-VPC prefix list, so EDH's security groups do not trust PAI hosts."
      cli                   = ["aws ec2 associate-vpc-cidr-block --region ${local.b_region} --vpc-id ${local.b_vpc} --cidr-block ${local.b_cidr}"]
      operator_root_address = "aws_vpc_ipv4_cidr_block_association.pai[0]"
      verify = {
        terraform_check = "op_n1_cidr_associated"
        doctor          = "OP-N1"
        commands        = ["aws ec2 describe-vpcs --region ${local.b_region} --vpc-ids ${local.b_vpc} --query \"Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='${local.b_cidr}'].CidrBlockState.State\" --output text  # expect: associated"]
      }
      rollback = ["aws ec2 disassociate-vpc-cidr-block --region ${local.b_region} --association-id \"$(aws ec2 describe-vpcs --region ${local.b_region} --vpc-ids ${local.b_vpc} --query \"Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='${local.b_cidr}'].AssociationId\" --output text)\"  # only after OP-T3"]
      notes = [
        "Associate the CIDR only after the EDH install has finished: an install trusts every CIDR that is associated at install time.",
        "AWS accepts a secondary block from the same RFC 1918 range as the VPC's primary CIDR, from 100.64.0.0/10 or from a publicly routable range, and never one that overlaps an existing route destination.",
        "Afterwards the PAI administrator applies edh-on-aws/infra again; PAI then creates its subnets and route tables (OP-N2, OP-N3).",
      ]
    }),
    merge(local.step_defaults, {
      id             = "OP-N2"
      phase          = "network"
      owner          = "PAI administrator"
      applicable     = local.pai_in_edh_vpc
      required       = local.pai_in_edh_vpc && local.pai_cidr_associated
      pending_inputs = local.pai_in_edh_vpc && !local.pai_cidr_associated ? ["the CIDR association of OP-N1"] : []
      requires       = ["OP-N1"]
      title          = "PAI creates its private subnets in the secondary CIDR (done by PAI's Terraform)"
      why            = "One PAI-owned subnet per Availability Zone that holds an EDH private subnet: no public IP addresses, tagged pai:protected=true and pai:network=${local.prefix}, never an edh: tag key. Nothing of EDH's network is changed."
      notes = concat(
        [for az in sort(keys(local.pai_subnet_plan)) : "${az} (${coalesce(local.pai_subnet_plan[az].az_id, "-")}): ${coalesce(local.pai_subnet_plan[az].cidr, "-")}, Name=${local.pai_subnet_plan[az].name}"],
        ["Created by the PAI administrator's `terraform -chdir=edh-on-aws/infra apply` after OP-N1. Foundation and components get them only after OP-I1."]
      )
      verify = {
        terraform_check = "op_n1_cidr_associated"
        doctor          = "OP-N2"
        commands        = ["aws ec2 describe-subnets --region ${local.b_region} --filters Name=vpc-id,Values=${local.b_vpc} Name=tag:pai:network,Values=${local.prefix} --query 'Subnets[].[AvailabilityZone,CidrBlock,SubnetId,MapPublicIpOnLaunch]' --output table"]
      }
      rollback = ["terraform -chdir=edh-on-aws/infra destroy  # PAI administrator, see OP-T3"]
    }),
    merge(local.step_defaults, {
      id             = "OP-N3"
      phase          = "network"
      owner          = "PAI administrator"
      applicable     = local.pai_in_edh_vpc
      required       = local.pai_in_edh_vpc && local.pai_cidr_associated
      pending_inputs = local.pai_in_edh_vpc && !local.pai_cidr_associated ? ["the CIDR association of OP-N1"] : []
      requires       = ["OP-N2"]
      title          = "PAI route tables send 0.0.0.0/0 to EDH's NAT gateway (done by PAI's Terraform)"
      why            = "Each PAI subnet gets its own PAI route table whose only default route is the NAT gateway that EDH's private route table of the same zone uses. There is no route to an internet gateway, and EDH's route tables are not changed."
      notes          = [for az in sort(keys(local.pai_subnet_plan)) : "${az}: 0.0.0.0/0 -> ${coalesce(local.pai_nat_by_az[az], "no EDH NAT gateway found")}"]
      verify = {
        terraform_check = null
        doctor          = "OP-N3"
        commands        = ["aws ec2 describe-route-tables --region ${local.b_region} --filters Name=vpc-id,Values=${local.b_vpc} Name=tag:pai:network,Values=${local.prefix} --query 'RouteTables[].[RouteTableId,Routes[?DestinationCidrBlock==`0.0.0.0/0`].NatGatewayId|[0]]' --output table"]
      }
      rollback = ["terraform -chdir=edh-on-aws/infra destroy  # PAI administrator, see OP-T3"]
    }),
    merge(local.step_defaults, {
      id             = "OP-N4"
      phase          = "network"
      applicable     = local.pai_in_edh_vpc && var.request_s3_gateway_endpoint
      required       = false
      pending_inputs = local.pai_in_edh_vpc && var.request_s3_gateway_endpoint ? local.pending_routes : []
      requires       = ["OP-N3"]
      title          = "Give the PAI route tables an S3 gateway endpoint (recommended)"
      why            = "Training data and container image layers then reach Amazon S3 without NAT gateway data charges."
      cli = [
        var.existing_s3_gateway_endpoint_id != null
        ? "aws ec2 modify-vpc-endpoint --region ${local.b_region} --vpc-endpoint-id ${var.existing_s3_gateway_endpoint_id} --add-route-table-ids ${local.b_rtbs}"
        : "aws ec2 create-vpc-endpoint --region ${local.b_region} --vpc-id ${local.b_vpc} --vpc-endpoint-type Gateway --service-name com.amazonaws.${local.b_region}.s3 --route-table-ids ${local.b_rtbs} --tag-specifications 'ResourceType=vpc-endpoint,Tags=[{Key=Name,Value=${local.prefix}-s3},{Key=Project,Value=${var.project_name}}]'"
      ]
      verify = {
        terraform_check = null
        doctor          = "OP-N4"
        commands        = ["aws ec2 describe-vpc-endpoints --region ${local.b_region} --filters Name=vpc-id,Values=${local.b_vpc} Name=service-name,Values=com.amazonaws.${local.b_region}.s3 --query 'VpcEndpoints[].[VpcEndpointId,RouteTableIds]' --output json"]
      }
      rollback = [
        var.existing_s3_gateway_endpoint_id != null
        ? "aws ec2 modify-vpc-endpoint --region ${local.b_region} --vpc-endpoint-id ${var.existing_s3_gateway_endpoint_id} --remove-route-table-ids ${local.b_rtbs}"
        : "aws ec2 delete-vpc-endpoints --region ${local.b_region} --vpc-endpoint-ids <vpce-id created in this step>"
      ]
      notes = ["The endpoint's routes live in PAI's route tables, which have no in-line routes, so PAI applies keep them. Default (full access) endpoint policy."]
    }),
    merge(local.step_defaults, {
      id                    = "OP-N8"
      phase                 = "network"
      applicable            = length(var.edh_clients_prefix_list_entries) > 0
      required              = length(var.edh_clients_prefix_list_entries) > 0 && local.clients_prefix_list_id != null
      pending_inputs        = length(var.edh_clients_prefix_list_entries) > 0 && local.clients_prefix_list_id == null ? ["the prefix list ${var.edh_cluster_id}-Clients-IP_V4 (not found)"] : []
      title                 = "Allow PAI machine clients in EDH's client prefix list"
      why                   = "EDH's internet-facing portal and DCV gateway accept only the CIDRs in ${var.edh_cluster_id}-Clients-IP_V4."
      cli                   = length(var.edh_clients_prefix_list_entries) > 0 ? ["aws ec2 modify-managed-prefix-list --region ${local.b_region} --prefix-list-id ${local.b_pl_clients} --current-version ${local.b_pl_version} --add-entries ${join(" ", [for e in var.edh_clients_prefix_list_entries : "'Cidr=${e.cidr},Description=${e.description}'"])}"] : []
      operator_root_address = "aws_ec2_managed_prefix_list_entry.clients"
      verify = {
        terraform_check = "op_n8_clients_prefix_list"
        doctor          = "OP-N8"
        commands        = ["aws ec2 get-managed-prefix-list-entries --region ${local.b_region} --prefix-list-id ${local.b_pl_clients} --output table"]
      }
      rollback = length(var.edh_clients_prefix_list_entries) > 0 ? ["aws ec2 modify-managed-prefix-list --region ${local.b_region} --prefix-list-id ${local.b_pl_clients} --current-version ${local.b_pl_version} --remove-entries ${join(" ", [for e in var.edh_clients_prefix_list_entries : "Cidr=${e.cidr}"])}"] : []
      notes    = ["Never add 0.0.0.0/0. The list has a fixed maximum number of entries; check that the new entries fit."]
    }),
    merge(local.step_defaults, {
      id    = "OP-N9"
      phase = "network"
      title = "Keep every PAI CIDR out of every EDH trusted-VPC prefix list"
      why   = "EDH's security groups trust all traffic from the CIDRs in <cluster_id>-VPC-IP_V4. An EDH install puts every CIDR associated at install time into its list, PAI's included, so a new install into this VPC must be fixed at once."
      cli = concat(
        [for id, pl in data.aws_ec2_managed_prefix_list.edh_vpc_trust : "aws ec2 get-managed-prefix-list-entries --region ${local.b_region} --prefix-list-id ${id}  # ${pl.name}"],
        ["aws ec2 modify-managed-prefix-list --region ${local.b_region} --prefix-list-id <list-id> --current-version <version> --remove-entries Cidr=<entry that overlaps a PAI CIDR>  # only when an entry overlaps ${join(", ", coalescelist(local.pai_cidrs_for_trust, ["<pai-cidr>"]))}"]
      )
      verify = {
        terraform_check = "op_n9_pai_cidr_not_in_edh_trust_lists"
        doctor          = "OP-N9"
        commands        = []
      }
      rollback = ["Re-add an entry only after PAI has been removed from the account."]
      notes    = ["Action is needed only when the check reports an overlap; the entry belongs to EDH's stack, so use the CLI."]
    }),
    merge(local.step_defaults, {
      id       = "OP-N10"
      phase    = "network"
      required = length(var.vpc_bpa_subnet_exclusions) > 0
      title    = "Exclude EDH's internet-facing public subnets from VPC Block Public Access, where it blocks ingress"
      why      = "When VPC Block Public Access blocks ingress in this account and Region, EDH's portal load balancer and DCV gateway are unreachable from the internet until their public subnets are excluded. Exclude only these subnets, never the VPC. Users on a private network (VPN, Direct Connect or Session Manager port forwarding) need no exclusion."
      cli = concat(
        ["aws ec2 describe-vpc-block-public-access-options --region ${local.b_region} --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' --output text  # off: nothing to do"],
        [for x in local.bpa_exclusions : "aws ec2 create-vpc-block-public-access-exclusion --region ${local.b_region} --subnet-id ${x.subnet_id} --internet-gateway-exclusion-mode ${x.mode} --tag-specifications 'ResourceType=vpc-block-public-access-exclusion,Tags=[{Key=Project,Value=${var.project_name}},{Key=Purpose,Value=EDH-endpoints}]'"]
      )
      verify = {
        terraform_check = null
        doctor          = "OP-N10"
        commands        = ["aws ec2 describe-vpc-block-public-access-exclusions --region ${local.b_region} --max-results 100 --query 'VpcBlockPublicAccessExclusions[].[ExclusionId,ResourceArn,InternetGatewayExclusionMode,State]' --output table"]
      }
      rollback = ["aws ec2 delete-vpc-block-public-access-exclusion --region ${local.b_region} --exclusion-id <exclusion-id>  # per exclusion created in this step"]
      notes = concat(
        length(var.vpc_bpa_subnet_exclusions) > 0 ? [] : ["No subnets were chosen (vpc_bpa_subnet_exclusions), so the commands list EDH's public subnets: run them only if the mode is not off and users reach EDH over the internet."],
        [
          "PAI subnets are private and never need an exclusion.",
          "allow-bidirectional is for the subnets of internet-facing load balancers. In block-bidirectional mode, outbound traffic through a NAT gateway also needs allow-egress on the NAT gateway's subnet (aws ec2 describe-nat-gateways --nat-gateway-ids <nat-id> --query 'NatGateways[0].SubnetId').",
        ]
      )
    }),
    # ---------------------------------------------------------------- peering (peered topology)
    merge(local.step_defaults, {
      id             = "OP-P1"
      phase          = "peering"
      applicable     = !local.pai_in_edh_vpc
      required       = !local.pai_in_edh_vpc && length(local.pending_peering) == 0
      pending_inputs = local.pai_in_edh_vpc ? [] : local.pending_peering
      title          = "Accept PAI's VPC peering request"
      why            = "In the peered topology PAI keeps its own VPC; PAI created the request without accepting it."
      cli            = ["aws ec2 accept-vpc-peering-connection --region ${local.b_region} --vpc-peering-connection-id ${local.b_pcx}"]
      verify = {
        terraform_check = "peered_request_accepted"
        doctor          = "OP-P1"
        commands        = ["aws ec2 describe-vpc-peering-connections --region ${local.b_region} --vpc-peering-connection-ids ${local.b_pcx} --query 'VpcPeeringConnections[0].Status.Code' --output text  # expect: active"]
      }
      rollback = ["Remove the OP-P2 routes; the PAI administrator then deletes the connection by destroying edh-on-aws/infra."]
    }),
    merge(local.step_defaults, {
      id             = "OP-P2"
      phase          = "peering"
      applicable     = !local.pai_in_edh_vpc
      required       = !local.pai_in_edh_vpc && length(local.pending_peering) == 0
      pending_inputs = local.pai_in_edh_vpc ? [] : local.pending_peering
      requires       = ["OP-P1"]
      title          = "Route the PAI VPC CIDRs to the peering from EDH's private route tables"
      why            = "Desktops reach PAI services over the peering; the PAI side adds its own routes."
      cli            = flatten([for rt in local.edh_private_route_table_ids : [for c in local.pai_vpc_cidrs : "aws ec2 create-route --region ${local.b_region} --route-table-id ${rt} --destination-cidr-block ${c} --vpc-peering-connection-id ${local.b_pcx}"]])
      verify = {
        terraform_check = null
        doctor          = "OP-P2"
        commands        = ["aws ec2 describe-route-tables --region ${local.b_region} --route-table-ids ${join(" ", coalescelist(local.edh_private_route_table_ids, ["<edh-route-table-ids>"]))} --query 'RouteTables[].Routes[?VpcPeeringConnectionId==`${local.b_pcx}`]' --output json"]
      }
      rollback = flatten([for rt in local.edh_private_route_table_ids : [for c in local.pai_vpc_cidrs : "aws ec2 delete-route --region ${local.b_region} --route-table-id ${rt} --destination-cidr-block ${c}"]])
    }),
    # ---------------------------------------------------------------- IAM
    merge(local.step_defaults, {
      id    = "OP-I1"
      phase = "iam"
      title = "Attach the PAI guardrail ${local.guardrail_policy_name} to EDH's controller role"
      why   = "EDH's controller role can stop, terminate and change instances, cancel capacity reservations and change Auto Scaling groups across the whole account. The guardrail is deny-only: with it, EDH's roles can no longer change, delete or re-tag PAI resources tagged pai:protected=true, and nothing EDH does with its own resources changes. PAI releases its subnets in the EDH VPC to its other components only after this step."
      cli = concat(
        [for a in local.policy_attachments : "aws iam attach-role-policy --role-name ${a.role_name} --policy-arn ${a.policy_arn}${a.required ? "" : "  # recommended"}" if a.step_id == "OP-I1"],
        [for arn in local.guardrail_superseded_policy_arns : "aws iam detach-role-policy --role-name ${local.b_ctrl} --policy-arn ${arn}  # superseded revision: only after the current one verifies"]
      )
      operator_root_address = "aws_iam_role_policy_attachment.pai"
      verify = {
        terraform_check = "op_i1_guardrail_attached"
        doctor          = "OP-I1"
        commands = [
          "aws iam list-attached-role-policies --role-name ${local.b_ctrl} --query \"AttachedPolicies[?PolicyArn=='${local.guardrail_policy_arn}'].PolicyName\" --output text",
          "aws iam simulate-principal-policy --policy-source-arn ${local.b_ctrl_arn} --action-names ec2:TerminateInstances --resource-arns 'arn:${local.partition}:ec2:${local.b_region}:${local.account_id}:instance/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny",
          "aws iam simulate-principal-policy --policy-source-arn ${local.b_ctrl_arn} --action-names ec2:CancelCapacityReservation --resource-arns 'arn:${local.partition}:ec2:${local.b_region}:${local.account_id}:capacity-reservation/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny",
        ]
      }
      rollback = [for a in local.policy_attachments : "aws iam detach-role-policy --role-name ${a.role_name} --policy-arn ${a.policy_arn}  # last step of the teardown (OP-T2)" if a.step_id == "OP-I1"]
      notes = concat(
        [
          "Review the policy document in inputs.policy_documents.guardrail: it contains Deny statements only.",
          "Confirm that each role has a free managed-policy slot (IAM limits managed policies per role).",
          "Recommended roles carry account-wide EC2, capacity or Auto Scaling rights of EDH's desktop placement, capacity and pool functions. To cover a further EDH role, the PAI administrator adds it to guardrail_extra_role_names and renders a new revision.",
          "PAI never edits an attached revision: a PAI release that changes the guardrail renders a new revision, and this step runs once more for it.",
        ],
        ["Reserved desktops keep working: EDH may still launch into reservations tagged pai:capacity-use=edh-desktops, but never cancel, change or re-tag them (OP-I1.1 proves it)."],
        [for arn in local.edh_lambda_function_arns : "If its role is not among the roles above, find the role of this EDH function, which may terminate instances account-wide: aws lambda get-function-configuration --function-name ${arn} --query Role --output text"],
        ["EDH's Spot interruption capture function (on clusters that have it) may create and deregister images account-wide, PAI images included: add its role to guardrail_extra_role_names. Find it with: aws lambda get-function-configuration --region ${local.b_region} --function-name ${var.edh_cluster_id}-SpotInterruptionCapture --query Role --output text"],
        length(local.guardrail_superseded_policy_arns) > 0 ? ["Revision swap: attach the current revision, let the PAI administrator verify it, then detach the superseded revisions listed above."] : []
      )
    }),
    merge(local.step_defaults, {
      id       = "OP-I1.1"
      phase    = "iam"
      owner    = "PAI administrator"
      required = local.desktop_reservations_in_use
      requires = ["OP-I1"]
      title    = "Prove by IAM policy simulation that EDH can launch reserved desktops but cannot change their reservations (read only)"
      why      = "The guardrail denies EDH's roles launches into capacity reservations tagged pai:protected=true, except into reservations that are also tagged pai:capacity-use=edh-desktops, which back reserved desktops. Before the first reserved desktop, simulating the controller role's calls shows both directions: a launch is denied without the desktop tag and allowed with it, and cancelling, modifying or re-tagging a desktop reservation stays denied."
      verify = {
        terraform_check = null
        doctor          = "OP-I1.1"
        commands = [
          "aws iam simulate-principal-policy --policy-source-arn ${local.b_ctrl_arn} --action-names ec2:RunInstances --resource-arns '${local.b_cr_arn}' --context-entries ${local.b_ctx_protected} --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny (a pai:protected reservation without the desktop tag)",
          "aws iam simulate-principal-policy --policy-source-arn ${local.b_ctrl_arn} --action-names ec2:RunInstances --resource-arns '${local.b_cr_arn}' --context-entries ${local.b_ctx_protected} ${local.b_ctx_desktops} --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: allowed (a reservation for desktops)",
          "aws iam simulate-principal-policy --policy-source-arn ${local.b_ctrl_arn} --action-names ${join(" ", local.desktop_reservation_change_actions)} --resource-arns '${local.b_cr_arn}' --context-entries ${local.b_ctx_protected} ${local.b_ctx_desktops} --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny for each",
        ]
      }
      notes = concat(
        [
          "`pai edh admin bundle verify --aws` runs the same simulations. They need iam:SimulatePrincipalPolicy on EDH's controller role and change nothing.",
          "Reserved desktops need the tagged launch to be allowed. implicitDeny there means that EDH's own controller policy, a permissions boundary or a service control policy refuses it; explicitDeny means that a guardrail revision without the desktop exemption is attached.",
          "Any EDH user can name a desktop reservation by its id, so its seats are shared: keep the number of reserved desktops at or below the reservation's instance count.",
        ],
        [
          for r in local.capacity_reservations_for_bundle :
          "${coalesce(r.id, r.key)}: ${r.managed_by == "existing" ? "listed in existing_capacity_reservation_ids; edh-on-aws/infra added the two tags" : "created by edh-on-aws/infra with the two tags"}."
        ]
      )
    }),
    merge(local.step_defaults, {
      id                    = "OP-I2"
      phase                 = "iam"
      applicable            = var.enable_batch_front_door
      required              = var.enable_batch_front_door && local.bfd_submit_policy_arn != null
      pending_inputs        = var.enable_batch_front_door && local.bfd_submit_policy_arn == null ? ["the Batch submit policy (created by the next apply of edh-on-aws/infra)"] : []
      title                 = "Attach the PAI Batch submit policy to EDH's controller role"
      why                   = "EDH's own controller policy allows Batch submissions only to edh-* names. This allow policy adds the PAI front-door queues and job-definition revisions, and only while they carry the EDH visibility and pai:protected tags."
      cli                   = local.bfd_submit_policy_arn == null ? [] : ["aws iam attach-role-policy --role-name ${local.b_ctrl} --policy-arn ${local.bfd_submit_policy_arn}"]
      operator_root_address = "aws_iam_role_policy_attachment.pai"
      verify = {
        terraform_check = null
        doctor          = "OP-I2"
        commands        = local.bfd_submit_policy_arn == null ? [] : ["aws iam list-attached-role-policies --role-name ${local.b_ctrl} --query \"AttachedPolicies[?PolicyArn=='${local.bfd_submit_policy_arn}'].PolicyName\" --output text"]
      }
      rollback = local.bfd_submit_policy_arn == null ? [] : ["aws iam detach-role-policy --role-name ${local.b_ctrl} --policy-arn ${local.bfd_submit_policy_arn}"]
      notes    = ["Review the policy document in inputs.policy_documents.batch_submit: no iam:PassRole, no job-definition or queue writes."]
    }),
    merge(local.step_defaults, {
      id                    = "OP-I3"
      phase                 = "iam"
      applicable            = var.enable_desktop_containers || local.dsw_enabled
      required              = (var.enable_desktop_containers || local.dsw_enabled) && local.edh_vdi_role_name != null
      pending_inputs        = (var.enable_desktop_containers || local.dsw_enabled) && local.edh_vdi_role_name == null ? ["EDH's desktop role (/edh/${var.edh_cluster_id}/configuration/VdiNodeIAMRole)"] : []
      title                 = "Attach the PAI desktop policies (container pulls, desktop software reads) to EDH's desktop role"
      why                   = "Every EDH desktop shares EDH's desktop role. Containers on desktops (enable_desktop_containers): the read-only ECR policy lets it pull the PAI images (repository/${local.desktop_ecr_prefix}/*) for `pai edh container pull` and the isaaclab-image add-on; it allows ecr:GetAuthorizationToken and the three pull actions, nothing else. PAI desktop software (enable_desktop_software): the desktop read policy lets every PAI document read the settings parameter ${local.dsw_parameter_name} (the release floor) and the runtime library document, plus the Isaac Sim mirror object and a private fork's pai CLI source archive if configured; it never allows ssm:SendCommand."
      cli                   = [for a in local.b_op_i3 : "aws iam attach-role-policy --role-name ${local.b_vdi} --policy-arn ${a.policy_arn}"]
      operator_root_address = "aws_iam_role_policy_attachment.pai"
      verify = {
        terraform_check = null
        doctor          = "OP-I3"
        commands        = [for a in local.b_op_i3 : "aws iam list-attached-role-policies --role-name ${local.b_vdi} --query \"AttachedPolicies[?PolicyArn=='${a.policy_arn}'].PolicyName\" --output text"]
      }
      rollback = [for a in local.b_op_i3 : "aws iam detach-role-policy --role-name ${local.b_vdi} --policy-arn ${a.policy_arn}${a.policy_arn == local.desktop_ecr_policy_arn ? "  # images already pulled keep working" : "  # desktops then refuse the PAI documents (they cannot read their settings)"}"]
      notes = concat(
        var.enable_desktop_containers ? ["Review the policy document in inputs.policy_documents.desktop_ecr_read. On a desktop, `pai edh container check` shows whether the role can pull."] : [],
        local.dsw_enabled ? [
          "Review the policy document in inputs.policy_documents.desktop_software_read: ssm:GetParameter on ${local.dsw_parameter_name} and ssm:GetDocument on the runtime library only (plus the mirror object and the pai CLI source archive, if configured).",
          "Before the apply that creates the PAI desktop documents, the PAI administrator renders them from a site file kept outside the repository: python3 -I edh-on-aws/desktop/render.py --site <site file>, then terraform apply with enable_desktop_software = true.",
          "Desktops need AWS CLI v2 (EDH's bootstrap installs it).",
        ] : [],
        length(local.dsw_read_superseded_policy_arns) > 0 ? ["After the new revision verifies, detach the superseded desktop read policies: ${join(", ", local.dsw_read_superseded_policy_arns)}."] : [],
      )
    }),
    merge(local.step_defaults, {
      id                    = "OP-I4"
      phase                 = "iam"
      applicable            = local.catalog_active
      required              = false
      pending_inputs        = local.catalog_active && local.edh_vdi_role_name == null ? ["EDH's desktop role (/edh/${var.edh_cluster_id}/configuration/VdiNodeIAMRole)"] : []
      title                 = "Attach the read-only policy for PAI run records and run outputs to EDH's desktop role (optional)"
      why                   = "For desktops without IAM Identity Center: `pai edh runs` reads the run records and the run outputs (edh-runs/ in the checkpoints and models buckets) with EDH's desktop role. The policy only lists and reads. Every desktop shares the role, so every desktop user can read the team's runs. Engineers with IAM Identity Center get the same statements in their permission set instead (OP-A1)."
      cli                   = local.catalog_active ? ["aws iam attach-role-policy --role-name ${local.b_vdi} --policy-arn ${local.runs_read_policy_arn}"] : []
      operator_root_address = "aws_iam_role_policy_attachment.pai"
      verify = {
        terraform_check = null
        doctor          = "OP-I4"
        commands        = local.catalog_active ? ["aws iam list-attached-role-policies --role-name ${local.b_vdi} --query \"AttachedPolicies[?PolicyArn=='${local.runs_read_policy_arn}'].PolicyName\" --output text"] : []
      }
      rollback = local.catalog_active ? ["aws iam detach-role-policy --role-name ${local.b_vdi} --policy-arn ${local.runs_read_policy_arn}"] : []
      notes    = ["Review the policy document in inputs.policy_documents.runs_read: s3:ListBucket and s3:GetObject on the records (v1/) and on edh-runs/ only."]
    }),
    # ---------------------------------------------------------------- EDH configuration
    merge(local.step_defaults, {
      id       = "OP-C1"
      required = false
      title    = "Give the EDH portal a trusted certificate and DNS name (recommended)"
      why      = "With EDH's default self-signed certificate, which matches no host name, every user must pin the certificate before the CLI connects; TLS verification is never turned off."
      cli      = ["pai edh admin tls-pin --from-acm ${local.b_cert}  # prints edh.tlsPinSha256 while the default certificate is in use"]
      ui       = ["Follow EDH's documented procedure to replace the certificate of the portal load balancer and to update LoadBalancerDNSName and DCVEntryPointDNSName in EDH's configuration."]
      verify = {
        terraform_check = "op_c1_portal_certificate"
        doctor          = "OP-C1"
        commands        = []
      }
      rollback = ["Restore the previous listener certificate."]
      notes = concat(
        local.edh_portal_default_name ? ["The portal currently uses the load balancer's own DNS name, so it serves EDH's default certificate."] : [],
        ["The DCV gateway serves a certificate of its own: EDH's DCV load balancer passes TLS through to the gateway, so neither the portal pin nor the portal certificate covers it, and EDH publishes no reference fingerprint for it. To let users verify it, give the gateway a certificate from a CA that their DCV clients trust; they then connect with `pai edh desktop connect --cert-policy strict`."]
      )
    }),
    merge(local.step_defaults, {
      id    = "OP-C6"
      title = "Create the PAI directory groups; give each engineer an EDH user"
      why   = "The PAI desktop project grants access by group (OP-C4.1). Onboarding an engineer is two commands: an EDH administrator creates the user, the engineer signs in once and the CLI keeps a scoped, renewable token."
      ui    = ["Create the group pai-users, and pai-viewers and pai-image-owners only for the optional projects pai-review and pai-image-bake (EDH admin portal for a directory that EDH manages; the directory's own tools for an existing Active Directory or OpenLDAP)."]
      cli = [
        "pai edh login --user <admin user> --role operator      # an EDH administrator's own 8-hour token",
        "pai edh admin user add <user> --email <email>           # random compliant password, shown once; group pai-users",
        "pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv  # bulk: passwords go into that new owner-only file",
        "pai edh login --user <user>                             # run by each engineer: password prompt, then a scoped, renewable token",
      ]
      verify = {
        terraform_check = null
        doctor          = "OP-C6"
        commands        = ["pai edh whoami  # run by the engineer"]
      }
      rollback = ["pai edh admin user remove <user>  # offboarding: revokes the user's API tokens first"]
      notes = [
        "Passwords are never stored or logged. On clusters that restrict logins to directory groups, the PAI groups must be among them.",
        "Only engineers without an EDH user need `pai edh admin user add`; in an existing directory, add them to pai-users there.",
      ]
    }),
    merge(local.step_defaults, {
      id       = "OP-C4.1"
      requires = ["OP-C6"]
      title    = "Create the PAI desktop project, link the desktop budget and attach EDH's Ubuntu 24.04 stack"
      why      = "Users create their desktops themselves in project ${var.desktop_project}, on ${local.edh_base_stack}: no PAI image is needed. EDH refuses new desktops in the project while its budget ${local.desktop_budget_name} is exceeded."
      ui = concat(
        [for p in local.catalog.projects : "Admin > Projects > create ${p.project_name}: allowed groups ${join(", ", p.allowed_groups)}${p.aws_budget == null ? "" : "; AWS budget ${p.aws_budget}"}." if !p.optional],
        ["Admin > Projects > ${var.desktop_project}: add ${local.edh_base_stack} (base OS ubuntu2404)."],
        [for p in local.catalog.projects : "Optional: create ${p.project_name} (${p.description}): allowed groups ${join(", ", p.allowed_groups)}." if p.optional],
        ["Optional, for image bakes: Admin > Projects > pai-image-bake: add ${local.edh_base_stack} (the builder of `pai edh image bake`)."]
      )
      rest     = ["POST /api/projects per entry of inputs.catalog.projects. PUT replaces every association, so later edits read the project, merge and write it back."]
      verify   = { terraform_check = null, doctor = "OP-C4", commands = [] }
      rollback = ["Detach the stacks, then deactivate the projects."]
      notes = [
        "Each team points its desktops at the project once: pai edh init --cluster-id ${var.edh_cluster_id} --project ${var.desktop_project} (edh.project).",
        "No PAI project allows all users (*), and no PAI stack is attached to project default.",
      ]
    }),
    merge(local.step_defaults, {
      id         = "OP-C5"
      applicable = var.enable_batch_front_door && length(var.batch_allowed_users) > 0
      required   = var.enable_batch_front_door && length(var.batch_allowed_users) > 0
      requires   = ["OP-I2"]
      title      = "Limit EDH's Batch pages and API to the PAI users"
      why        = "Only on an EDH cluster that also serves non-PAI users: without this overlay every user of the cluster can submit to the PAI front door."
      cli = [
        "aws ssm get-parameter --region ${local.b_region} --name ${local.batch_overlay_name} --query Parameter.Value --output text  # record the previous value first",
        "aws ssm put-parameter --region ${local.b_region} --type String --overwrite --name ${local.batch_overlay_name} --value '${local.batch_overlay_value}'",
      ]
      verify = {
        terraform_check = null
        doctor          = "OP-C5"
        commands        = ["aws ssm get-parameter --region ${local.b_region} --name ${local.batch_overlay_name} --query Parameter.Value --output text"]
      }
      rollback = ["aws ssm put-parameter --region ${local.b_region} --type String --overwrite --name ${local.batch_overlay_name} --value '<recorded value>'  # or: aws ssm delete-parameter --region ${local.b_region} --name ${local.batch_overlay_name}"]
      notes    = ["EDH reads the overlay within about 10 minutes."]
    }),
    merge(local.step_defaults, {
      id       = "OP-C9"
      required = false
      title    = "Decide on desktop screenshots (attestation)"
      why      = "EDH can capture desktop screenshots; decide whether that is acceptable for the scenes PAI users work on."
      ui       = ["Record the decision where the team keeps its adoption decisions."]
      verify   = { terraform_check = null, doctor = null, commands = [] }
    }),
    merge(local.step_defaults, {
      id         = "OP-C8"
      applicable = local.desktop_reservations_in_use
      required   = false
      optional   = true
      title      = "Hardening, only if this cluster has HPC queues for other users: restrict capacity_reservation_id on them"
      why        = "PAI uses no HPC queue. The guardrail lets EDH launch into the reservations for PAI desktops, so a job on an HPC queue whose users may choose capacity_reservation_id could take seats that reserved desktops count on."
      ui         = ["On every HPC queue that other users submit to, add capacity_reservation_id to the queue's restricted_parameters (queue_mapping.yml)."]
      verify     = { terraform_check = null, doctor = null, commands = [] }
      rollback   = ["Remove capacity_reservation_id from restricted_parameters again."]
      notes      = ["Nothing to do on a cluster without HPC queues."]
    }),
    # ---------------------------------------------------------------- optional: PAI desktop images and stacks
    merge(local.step_defaults, {
      id       = "OP-C7"
      owner    = "PAI maintainers"
      required = false
      optional = true
      requires = ["OP-C4.1"]
      title    = "Bake the PAI desktop image (optional)"
      why      = "A speed-up for teams that want desktops with Isaac Sim and Isaac Lab already installed and validated, instead of installing them with `pai edh desktop install` on EDH's default Ubuntu 24.04 stack. The version catalog keeps the current image (N) and the previous one (N-1)."
      cli = [
        "pai edh image bake  # dry run: the plan with the exact EDH and SSM requests",
        "pai edh image bake --execute --yes  # then: pai edh admin stack create --from-image <ami-id>",
      ]
      verify   = { terraform_check = null, doctor = "OP-C7", commands = ["pai edh image list"] }
      rollback = ["Keep the previous image (N-1); deregister older ones."]
      notes = [
        "The bake runs on a temporary EDH desktop of project pai-image-bake on ${local.edh_base_stack}: EDH's bootstrap installs the NVIDIA GRID driver and PAI never installs one. PAI's documents (image-prepare, setup, image-generalize) install the software, the maintainer's own AWS credentials create a private AMI tagged pai:stack and pai:protected=true, and EDH deletes the builder. It needs enable_desktop_image_documents = true, project pai-image-bake with ${local.edh_base_stack} attached, and the image policy on the maintainer's AWS identity (OP-A1).",
        "With a PAI image, the PAI administrator sets stack_ami_ids.candidate to it and renders the next bundle revision; after the candidate tests, stack_ami_ids.promoted.",
      ]
    }),
    merge(local.step_defaults, {
      id       = "OP-C2"
      required = false
      optional = true
      title    = "Create the PAI VDI profiles for PAI desktop images"
      why      = "Only for the stacks of PAI desktop images (OP-C3). Exact single-GPU sizes only (a pattern such as g6e.* would also offer multi-GPU sizes), on every EDH private subnet."
      cli      = ["pai edh admin stack create --from-image latest --dry-run  # one idempotent step: a stack for the newest PAI image and the PAI GPU profile pai-gpu; run it again without --dry-run"]
      ui       = [for p in local.catalog.profiles : "Admin > Virtual desktops > VDI profiles > create ${p.profile_name}: allowed instance types ${p.pattern_allowed_instance_types}; allowed subnets ${p.allowed_subnet_ids}; maximum root size ${p.max_root_size} GB."]
      rest     = ["POST /api/dcv/virtual_desktops/profiles, one call per entry of inputs.catalog.profiles (EDH administrator)."]
      verify = {
        terraform_check = null
        doctor          = "OP-C2"
        commands        = []
      }
      rollback = ["Deactivate the profiles (EDH refuses while a stack uses one)."]
      notes = concat(
        [
          "`pai edh admin stack create` gives the profile pai-gpu the single-GPU sizes of g6e and g7 (--families and --multi-gpu change that) and checks every size against the cluster's allow and deny lists, the Region's offerings and the x86_64 architecture.",
          "`pai edh admin stack register` (OP-C3) creates a missing pai-gpu profile with the sizes `stack create` selects; check that they match the values listed here (desktop_instance_types, by default the single-GPU sizes of g6e and g7).",
        ],
        length(local.extra_reserved_types) > 0 ? ["pai-gpu also allows the reservation instance types ${join(", ", local.extra_reserved_types)}, so reserved desktops can use it."] : []
      )
    }),
    merge(local.step_defaults, {
      id             = "OP-C3.2"
      required       = false
      optional       = true
      pending_inputs = local.pending_c32
      requires       = ["OP-C7"]
      title          = "Create or update the candidate stack pai-isaacsim6-candidate"
      why            = "The new image is tested in project pai-image-bake before users see it."
      ui             = ["Admin > Virtual desktops > Software stacks > pai-isaacsim6-candidate: AMI ${coalesce(local.ami_candidate, "<pending>")}, base OS ubuntu2404, root size 512, profile pai-gpu-candidate, share scope none."]
      cli            = local.ami_candidate == null ? [] : ["pai edh admin stack register --stack pai-isaacsim6-candidate --ami ${local.ami_candidate} --profile pai-gpu-candidate --share-scope none  # dry run; add --execute (later candidates: pai edh admin stack rollover)"]
      verify         = { terraform_check = null, doctor = "OP-C3", commands = [] }
      rollback       = ["Deactivate the stack, or set its previous AMI."]
    }),
    merge(local.step_defaults, {
      id             = "OP-C4.2"
      required       = false
      optional       = true
      pending_inputs = local.pending_c32
      requires       = ["OP-C3.2"]
      title          = "Attach pai-isaacsim6-candidate to project pai-image-bake"
      ui             = ["Admin > Projects > pai-image-bake: add the software stack pai-isaacsim6-candidate."]
      verify         = { terraform_check = null, doctor = "OP-C4", commands = [] }
      rollback       = ["Detach the stack."]
    }),
    merge(local.step_defaults, {
      id             = "OP-C3.3"
      required       = false
      optional       = true
      pending_inputs = local.pending_c33
      requires       = ["OP-C3.2"]
      title          = "Create or update the user stack pai-isaacsim6"
      why            = "The PAI desktop image for users (share scope project, so sessions can be shared inside the project)."
      ui             = ["Admin > Virtual desktops > Software stacks > pai-isaacsim6: AMI ${coalesce(local.ami_promoted, "<pending>")}, base OS ubuntu2404, root size 512, profile pai-gpu, share scope project (set at creation)."]
      cli            = local.ami_promoted == null ? [] : ["pai edh admin stack register --stack pai-isaacsim6 --ami ${local.ami_promoted} --profile pai-gpu --share-scope project  # dry run; add --execute (first time; later promotions: pai edh admin stack rollover)"]
      verify         = { terraform_check = null, doctor = "OP-C3", commands = [] }
      rollback       = ["Set the previous AMI (N-1)."]
    }),
    merge(local.step_defaults, {
      id             = "OP-C3.4"
      required       = false
      optional       = true
      pending_inputs = local.pending_c33
      requires       = ["OP-C3.3"]
      title          = "Create or update the lite stack pai-isaacsim6-lite"
      ui             = ["Admin > Virtual desktops > Software stacks > pai-isaacsim6-lite: AMI ${coalesce(local.ami_promoted, "<pending>")}, base OS ubuntu2404, root size 512, profile pai-gpu-lite, share scope project."]
      cli            = local.ami_promoted == null ? [] : ["pai edh admin stack register --stack pai-isaacsim6-lite --ami ${local.ami_promoted} --profile pai-gpu-lite --share-scope project  # dry run; add --execute"]
      verify         = { terraform_check = null, doctor = "OP-C3", commands = [] }
      rollback       = ["Set the previous AMI (N-1), or deactivate the stack."]
    }),
    merge(local.step_defaults, {
      id             = "OP-C4.3"
      required       = false
      optional       = true
      pending_inputs = local.pending_c33
      requires       = ["OP-C3.3", "OP-C4.1"]
      title          = "Attach the PAI stacks to project ${var.desktop_project}"
      ui             = ["Admin > Projects > ${var.desktop_project}: add the software stack pai-isaacsim6 (and pai-isaacsim6-lite once it is tested)."]
      verify         = { terraform_check = null, doctor = "OP-C4", commands = [] }
      rollback       = ["Detach the stacks."]
      notes          = ["Users need no stack setting: `pai edh desktop create` then picks pai-isaacsim6 from the stacks their project shows (edh.softwareStackId chooses another one)."]
    }),
    # ---------------------------------------------------------------- account administrator
    merge(local.step_defaults, {
      id       = "OP-A1"
      phase    = "account"
      owner    = "Account administrator"
      required = false
      title    = "Give engineers their own AWS identity (recommended)"
      why      = "Without IAM Identity Center, desktops have no per-user AWS identity: training from desktops goes through the EDH Batch front door, and engineers with AWS access launch it from their workstations.${local.dsw_enabled ? " With it, engineers install the PAI desktop software on their own desktops (`pai edh desktop install`) with the PAI desktop user policy." : ""}"
      ui = concat(
        ["IAM Identity Center: permission sets for PAI developers (PassRole only to PAI roles, narrowed by iam:PassedToService) and read-only viewers."],
        local.dsw_enabled ? [
          "Attach the customer managed policy ${local.dsw_user_policy_name} (path /${var.project_name}/) to the PAI developer permission set. That permission set (or role) holds no other ssm:SendCommand grant and no broad Systems Manager or EC2 rights: NoOtherDocuments covers SendCommand only.",
          "No role that carries ${local.dsw_user_policy_name} trusts sts:TagSession from other principals, and it is never attached to the principal that applies edh-on-aws/infra (deny_desktop_software_changes).",
        ] : [],
        local.dsw_image_policy_enabled ? ["Attach ${local.dsw_image_policy_name} (path /${var.project_name}/) to the PAI image owners' permission set or role only (`pai edh image bake`)."] : [],
      )
      cli = concat(
        local.dsw_enabled ? [
          "aws sso-admin attach-customer-managed-policy-reference-to-permission-set --instance-arn <instance-arn> --permission-set-arn <pai-developer-permission-set-arn> --customer-managed-policy-reference Name=${local.dsw_user_policy_name},Path=/${var.project_name}/",
          "aws sso-admin provision-permission-set --instance-arn <instance-arn> --permission-set-arn <pai-developer-permission-set-arn> --target-type ALL_PROVISIONED_ACCOUNTS",
          "aws iam attach-role-policy --role-name <pai-user-role> --policy-arn ${local.dsw_user_policy_arn}  # without IAM Identity Center",
        ] : [],
        local.dsw_image_policy_enabled ? [
          "aws sso-admin attach-customer-managed-policy-reference-to-permission-set --instance-arn <instance-arn> --permission-set-arn <pai-image-owner-permission-set-arn> --customer-managed-policy-reference Name=${local.dsw_image_policy_name},Path=/${var.project_name}/",
        ] : [],
      )
      verify = {
        terraform_check = null
        doctor          = "OP-A1"
        commands = concat(
          ["aws sts get-caller-identity"],
          local.dsw_enabled && length(local.dsw_user_document_keys) > 0 ? [
            "aws iam simulate-custom-policy --policy-input-list file://<user policy document, inputs.policy_documents.desktop_software_user> --action-names ssm:SendCommand --resource-arns ${local.dsw_document_arns["setup"]} arn:${local.partition}:ec2:${var.aws_region}:${local.account_id}:instance/i-0123456789abcdef0 --context-entries ContextKeyName=ssm:resourceTag/edh:ClusterId,ContextKeyValues=${var.edh_cluster_id},ContextKeyType=string ContextKeyName=ssm:resourceTag/edh:NodeType,ContextKeyValues=dcv_node,ContextKeyType=string  # expect allowed",
            "aws iam simulate-custom-policy --policy-input-list file://<user policy document> --action-names ssm:SendCommand --resource-arns arn:${local.partition}:ssm:${var.aws_region}::document/AWS-RunShellScript  # expect explicitDeny",
          ] : [],
        )
      }
      rollback = ["Remove the assignments; detach the PAI desktop user and image policies."]
    }),
    merge(local.step_defaults, {
      id    = "OP-A2"
      phase = "account"
      owner = "Account administrator (payer account)"
      title = "Activate the cost-allocation tags"
      why   = "The desktop budget filters on edh:JobProject and the training budget on Component; an inactive tag key leaves its budget at zero."
      cli   = ["aws ce update-cost-allocation-tags-status --cost-allocation-tags-status TagKey=Project,Status=Active TagKey=Environment,Status=Active TagKey=Component,Status=Active TagKey=edh:JobProject,Status=Active TagKey=edh:JobOwner,Status=Active TagKey=edh:ClusterId,Status=Active TagKey=pai:capacity-use,Status=Active"]
      verify = {
        terraform_check = null
        doctor          = null
        commands        = ["aws ce list-cost-allocation-tags --tag-keys Project Environment Component edh:JobProject edh:JobOwner edh:ClusterId pai:capacity-use --query 'CostAllocationTags[].[TagKey,Status]' --output table"]
      }
      notes = ["A tag key can be activated once it has appeared on a billed resource; new keys can take up to a day to show."]
    }),
    merge(local.step_defaults, {
      id       = "OP-A3"
      phase    = "account"
      owner    = "Account administrator"
      required = false
      title    = "Keep PAI identities away from EDH-owned resources (recommended)"
      why      = "A technical backstop for the ownership rule: PAI's deployer reads EDH but never writes it, nobody rewrites an attached PAI policy, and only PAI's deployer writes /${var.project_name}/edh/*."
      ui = [
        "Deny the PAI deployer ssm:PutParameter and ssm:DeleteParameter on parameter/edh/*, iam:AttachRolePolicy, iam:DetachRolePolicy and iam:PutRolePolicy on the EDH roles, and ec2:AssociateVpcCidrBlock and ec2:ModifyManagedPrefixList.",
        "Deny every PAI principal iam:CreatePolicyVersion, iam:SetDefaultPolicyVersion and iam:DeletePolicyVersion on policy${local.guardrail_path}pai-*.",
        "Allow ssm:PutParameter on parameter/${var.project_name}/edh/* to the PAI deployer only.",
        "Deny every principal except the PAI deployer ssm:CreateDocument, ssm:UpdateDocument*, ssm:DeleteDocument and ssm:ModifyDocumentPermission on document/${local.dsw_name_prefix}-*, and ssm:PutParameter and ssm:DeleteParameter* on parameter${local.dsw_parameter_name}. The PAI desktop user policy already denies them to PAI users.",
      ]
      verify   = { terraform_check = null, doctor = null, commands = [] }
      rollback = ["Detach the deny."]
    }),
    merge(local.step_defaults, {
      id         = "OP-A4"
      phase      = "account"
      owner      = "Account administrator"
      applicable = local.dsw_enabled && local.dsw_owner_scope
      required   = local.dsw_enabled && local.dsw_owner_scope
      title      = "Carry each engineer's EDH user name as a principal tag (owner scope of the PAI desktop software)"
      why        = "In the owner scope, the PAI desktop user policy lets an engineer run the PAI documents only on desktops whose edh:JobOwner tag equals the principal tag ${var.desktop_owner_principal_tag}."
      ui         = ["IAM Identity Center > Settings > Attributes for access control: add the key ${var.desktop_owner_principal_tag} with an administrator-managed value equal to the lowercase EDH user name (for example $${path:userName}), never a field users can edit."]
      verify     = { terraform_check = null, doctor = null, commands = [] }
      rollback   = ["Remove the attribute; the owner-scoped grant then matches no desktop."]
    }),
    merge(local.step_defaults, {
      id       = "OP-A5"
      phase    = "account"
      owner    = "Account administrator"
      required = false
      title    = "Block public sharing of SSM documents in this Region (recommended)"
      why      = "The PAI desktop documents run as root on desktops and are never shared; the account setting makes a public share impossible."
      cli      = ["aws ssm update-service-setting --region ${local.b_region} --setting-id /ssm/documents/console/public-sharing-permission --setting-value Disable"]
      verify = {
        terraform_check = null
        doctor          = null
        commands        = ["aws ssm get-service-setting --region ${local.b_region} --setting-id /ssm/documents/console/public-sharing-permission --query ServiceSetting.SettingValue --output text  # expect Disable"]
      }
      rollback = ["aws ssm update-service-setting --region ${local.b_region} --setting-id /ssm/documents/console/public-sharing-permission --setting-value Enable"]
    }),
  ]

  bundle_teardown = [
    merge(local.step_defaults, {
      id                 = "OP-T1"
      phase              = "edh_config"
      title              = "Remove the PAI catalog objects and overlays; offboard PAI users"
      why                = "Reverse of OP-C2 to OP-C7."
      ui                 = ["Detach every stack from the PAI projects (${local.edh_base_stack} stays in EDH's catalog); deactivate the PAI stacks that exist (pai edh admin stack retire), then the projects ${join(", ", [for p in local.catalog.projects : p.project_name])}, then the PAI profiles. Offboard users with `pai edh admin user remove <user>` (it revokes their tokens first)."]
      cli                = var.enable_batch_front_door && length(var.batch_allowed_users) > 0 ? ["aws ssm put-parameter --region ${local.b_region} --type String --overwrite --name ${local.batch_overlay_name} --value '<value recorded in OP-C5>'  # or delete-parameter"] : []
      requires_pai_state = ["Users have deleted their PAI desktops."]
    }),
    merge(local.step_defaults, {
      id                 = "OP-T2"
      phase              = "iam"
      requires           = ["OP-T1"]
      title              = "Detach the PAI policies from EDH's roles, the guardrail last"
      why                = "Reverse of OP-I4, OP-I3, OP-I2 and OP-I1. The guardrail protects PAI resources until PAI compute is gone."
      cli                = concat([for a in local.policy_attachments : "aws iam detach-role-policy --role-name ${a.role_name} --policy-arn ${a.policy_arn}" if a.step_id != "OP-I1"], [for a in local.policy_attachments : "aws iam detach-role-policy --role-name ${a.role_name} --policy-arn ${a.policy_arn}" if a.step_id == "OP-I1"])
      requires_pai_state = ["PAI compute is gone from the PAI subnets (Batch at 0 vCPUs or removed; Cosmos and Arena hosts removed)."]
      notes              = ["`terraform destroy` of edh-on-aws/infra fails with DeleteConflict while a PAI policy is still attached: that interlock is intended."]
    }),
    merge(local.step_defaults, {
      id       = "OP-T3"
      phase    = "network"
      owner    = "PAI administrator"
      requires = ["OP-T2"]
      title    = "Destroy edh-on-aws/infra (PAI subnets, route tables, policies, reservations, budgets)"
      cli = [
        "aws ec2 describe-network-interfaces --region ${local.b_region} --filters Name=subnet-id,Values=${length(local.pai_private_subnet_ids) > 0 ? join(",", local.pai_private_subnet_ids) : "<pai-subnet-ids>"} --query 'NetworkInterfaces[].NetworkInterfaceId'  # expect: []",
        "terraform -chdir=edh-on-aws/infra destroy",
      ]
      requires_pai_state = ["The Foundation no longer publishes the PAI subnets (back to its own network, or destroyed)."]
    }),
    merge(local.step_defaults, {
      id       = "OP-T4"
      phase    = "network"
      requires = ["OP-T3"]
      title    = "Remove the network changes of the setup: S3 endpoint, client entries, then the CIDR association"
      cli = concat(
        local.pai_in_edh_vpc && var.request_s3_gateway_endpoint ? ["aws ec2 delete-vpc-endpoints --region ${local.b_region} --vpc-endpoint-ids <vpce-id from OP-N4>  # or remove the PAI route tables from an existing endpoint"] : [],
        length(var.edh_clients_prefix_list_entries) > 0 ? ["aws ec2 modify-managed-prefix-list --region ${local.b_region} --prefix-list-id ${local.b_pl_clients} --current-version ${local.b_pl_version} --remove-entries ${join(" ", [for e in var.edh_clients_prefix_list_entries : "Cidr=${e.cidr}"])}"] : [],
        local.pai_in_edh_vpc ? ["aws ec2 disassociate-vpc-cidr-block --region ${local.b_region} --association-id \"$(aws ec2 describe-vpcs --region ${local.b_region} --vpc-ids ${local.b_vpc} --query \"Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='${local.b_cidr}'].AssociationId\" --output text)\""] : [],
        !local.pai_in_edh_vpc ? flatten([for rt in local.edh_private_route_table_ids : [for c in local.pai_vpc_cidrs : "aws ec2 delete-route --region ${local.b_region} --route-table-id ${rt} --destination-cidr-block ${c}"]]) : []
      )
      notes              = ["If you applied the AWS steps with edh-on-aws/operator: terraform -chdir=edh-on-aws/operator destroy removes OP-N1, OP-N8 and the attachments in one go."]
      requires_pai_state = ["edh-on-aws/infra is destroyed: no PAI subnet is left in the secondary CIDR."]
    }),
    merge(local.step_defaults, {
      id                 = "OP-T5"
      phase              = "network"
      applicable         = length(var.vpc_bpa_subnet_exclusions) > 0
      required           = length(var.vpc_bpa_subnet_exclusions) > 0
      requires           = ["OP-T4"]
      title              = "Remove the Block Public Access exclusions of OP-N10 that EDH no longer needs"
      cli                = ["aws ec2 delete-vpc-block-public-access-exclusion --region ${local.b_region} --exclusion-id <exclusion-id>"]
      requires_pai_state = []
    }),
  ]

  bundle_upgrade = [
    merge(local.step_defaults, {
      id    = "OP-U1"
      phase = "network"
      title = "After installing a new EDH cluster into this VPC, remove the PAI CIDRs from its trusted-VPC prefix list at once"
      why   = "The new install puts every CIDR associated with the VPC into <new_cluster_id>-VPC-IP_V4, PAI's included. The OP-N9 check and `pai edh admin bundle verify --aws` scan every EDH cluster in the account and flag it."
      cli   = ["aws ec2 modify-managed-prefix-list --region ${local.b_region} --prefix-list-id <new list id> --current-version <version> --remove-entries Cidr=${join(" Cidr=", coalescelist(local.pai_cidrs_for_trust, ["<pai-cidr>"]))}"]
    }),
    merge(local.step_defaults, {
      id    = "OP-U2"
      phase = "iam"
      title = "Before uninstalling the old EDH cluster, detach the PAI policies from its roles"
      why   = "The old cluster's roles keep their own revisions until then. If the old cluster's installer created this VPC, never run its plain uninstaller while PAI is deployed: it deletes resources PAI depends on. Remove PAI first, or hand the VPC over."
      cli   = ["aws iam detach-role-policy --role-name <old controller role> --policy-arn <PAI policy ARN>"]
    }),
    merge(local.step_defaults, {
      id    = "OP-U3"
      phase = "edh_config"
      owner = "PAI administrator"
      title = "Point PAI at the new cluster"
      why   = "Discovery, roles, the portal URL and the Batch submit policy follow edh_cluster_id. An EDH administrator applies the one-time setup of the new bundle revision for the new cluster; users run `pai edh login` once more."
      cli   = ["terraform -chdir=edh-on-aws/infra apply -var edh_cluster_id=<new cluster id>"]
    }),
  ]

  bundle_body = {
    pai      = local.bundle_pai
    edh      = local.bundle_edh
    inputs   = local.bundle_inputs
    steps    = local.bundle_steps
    teardown = local.bundle_teardown
    upgrade  = local.bundle_upgrade
  }

  bundle_digest = "sha256:${sha256(jsonencode(local.bundle_body))}"

  published_digest   = lookup(local.pai_edh_published, "bundle-digest", null)
  published_revision = try(tonumber(lookup(local.pai_edh_published, "bundle-revision", "0")), 0)
  bundle_revision = var.bundle_revision != null ? var.bundle_revision : (
    local.published_digest == local.bundle_digest ? max(local.published_revision, 1) : local.published_revision + 1
  )

  bundle_document = merge(local.bundle_body, {
    schema   = local.bundle_schema
    revision = local.bundle_revision
    digest   = local.bundle_digest
  })
  bundle_json = jsonencode(local.bundle_document)

  bundle_markdown = templatefile("${path.module}/templates/operator-bundle.md.tftpl", {
    doc              = local.bundle_document
    guardrail_arn    = local.guardrail_policy_arn
    tfvars_file      = "${local.bundle_basename}.operator.tfvars.json"
    applicable_steps = [for s in local.bundle_steps : s if s.applicable]
    skipped_steps    = [for s in local.bundle_steps : s.id if !s.applicable]
    teardown_steps   = [for s in local.bundle_teardown : s if s.applicable]
    upgrade_steps    = local.bundle_upgrade
    required_count   = length([for s in local.bundle_steps : s if s.required])
    pending_count    = length([for s in local.bundle_steps : s if s.applicable && length(s.pending_inputs) > 0 && !s.optional])
    optional_count   = length([for s in local.bundle_steps : s if s.applicable && s.optional])
  })

  # Inputs of ../operator (bundle.auto.tfvars.json there, or -var-file). Values only, no secrets.
  operator_tfvars = {
    aws_region         = var.aws_region
    edh_cluster_id     = var.edh_cluster_id
    project_name       = var.project_name
    bundle_digest      = local.bundle_digest
    bundle_revision    = local.bundle_revision
    edh_vpc_id         = local.edh_vpc_id
    pai_secondary_cidr = local.pai_in_edh_vpc ? var.pai_secondary_cidr : null
    policy_attachments = [
      for a in local.policy_attachments : {
        step_id                = a.step_id
        role_name              = a.role_name
        policy_arn             = a.policy_arn
        policy_sha256          = a.policy_sha256
        required               = a.required
        superseded_policy_arns = a.superseded_policy_arns
      }
    ]
    clients_prefix_list = length(var.edh_clients_prefix_list_entries) > 0 && local.clients_prefix_list_id != null ? {
      id      = local.clients_prefix_list_id
      entries = var.edh_clients_prefix_list_entries
    } : null
  }
  operator_tfvars_json = jsonencode(local.operator_tfvars)
}

# EDH roles with fixed names and account-wide EC2 or capacity rights (read only; an empty match is no error).
data "aws_iam_roles" "edh_capacity" {
  name_regex = "^${var.edh_cluster_id}-(DcvPlacementRole|CapacityExecutorRole|VdiPoolReconcilerRole|NestedVirtLauncherLambdaRole|CapacityReservationLambdaRole|AsgCapacityBumperRole)"
}

resource "local_file" "bundle_json" {
  count = var.write_bundle_files ? 1 : 0

  filename             = "${local.bundle_dir}/${local.bundle_basename}.bundle.json"
  content              = local.bundle_json
  file_permission      = "0640"
  directory_permission = "0750"

  # The policies the steps refer to exist before the bundle is handed over.
  depends_on = [aws_iam_policy.guardrail]
}

resource "local_file" "bundle_markdown" {
  count = var.write_bundle_files ? 1 : 0

  filename             = "${local.bundle_dir}/${local.bundle_basename}.bundle.md"
  content              = local.bundle_markdown
  file_permission      = "0640"
  directory_permission = "0750"

  depends_on = [aws_iam_policy.guardrail]
}

resource "local_file" "operator_tfvars" {
  count = var.write_bundle_files ? 1 : 0

  filename             = "${local.bundle_dir}/${local.bundle_basename}.operator.tfvars.json"
  content              = local.operator_tfvars_json
  file_permission      = "0640"
  directory_permission = "0750"

  depends_on = [aws_iam_policy.guardrail]
}
