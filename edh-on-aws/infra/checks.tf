# =============================================================================
# Warnings. A failed check never blocks plan or apply; each message names the bundle step that fixes it.
# The blocking verifier of the one-time setup is `pai edh admin bundle verify --aws` (exit code 9 on a
# failed required step); the blocking safety gate is the network release in ssm.tf.
# =============================================================================

check "edh_version_tested" {
  assert {
    condition     = can(regex("^26\\.11\\.", coalesce(local.edh_version, "unknown")))
    error_message = "EDH ${coalesce(local.edh_version, "unknown")} is not the tested release: edh-on-aws is tested with EDH 26.11.0."
  }
}

check "edh_high_scale" {
  assert {
    condition     = local.edh_high_scale
    error_message = "EDH's DCV high-scale mode is off (/edh/${var.edh_cluster_id}/dcv/high_scale_enabled), so there is no DCV gateway on port 443 for desktops."
  }
}

check "op_n1_cidr_associated" {
  assert {
    condition     = !local.pai_in_edh_vpc || local.pai_cidr_associated
    error_message = "Bundle step OP-N1 pending: ${coalesce(var.pai_secondary_cidr, "pai_secondary_cidr")} is not associated with the EDH VPC ${coalesce(local.edh_vpc_id, "-")}. PAI creates its subnets on the first apply after it is associated (one-time setup)."
  }
}

check "op_n2_pai_subnets_lifecycle" {
  assert {
    condition     = !local.pai_cidr_associated || !local.edh_vpc_created_by_edh || var.acknowledge_edh_vpc_lifecycle
    error_message = "The EDH installer created VPC ${local.edh_vpc_name}: set acknowledge_edh_vpc_lifecycle = true (PAI is removed before EDH is uninstalled), otherwise PAI creates no subnet there."
  }
}

check "op_i1_guardrail_attached" {
  assert {
    condition     = local.guardrail_attached_to_controller
    error_message = "Bundle step OP-I1 pending: ${local.guardrail_policy_name} is not attached to EDH's controller role ${coalesce(local.edh_controller_role_name, "-")}. Until it is, PAI does not release its subnets in the EDH VPC to the Foundation."
  }
}

check "op_i1_guardrail_extra_roles" {
  assert {
    condition     = length(local.guardrail_missing_on_extra_roles) == 0
    error_message = "Bundle step OP-I1 (recommended part): ${local.guardrail_policy_name} is not attached to ${join(", ", local.guardrail_missing_on_extra_roles)}."
  }
}

check "op_i1_superseded_guardrail_detached" {
  assert {
    condition     = length(local.guardrail_superseded_still_attached) == 0
    error_message = "Bundle step OP-I1: superseded guardrail revisions are still attached to EDH's controller role (${join(", ", local.guardrail_superseded_still_attached)}). Detach them once the current revision is attached and verified (one-time setup); then remove them from retained_guardrail_revisions."
  }
}

check "network_release" {
  assert {
    condition     = !local.pai_in_edh_vpc || !var.release_pai_network || length(local.pai_subnets_active) == 0 || local.release_enabled
    error_message = "The PAI subnets exist but are not released to the Foundation (/${var.project_name}/edh/network-release): bundle step OP-I1 (the guardrail) is pending."
  }
}

check "op_n9_pai_cidr_not_in_edh_trust_lists" {
  assert {
    condition     = length(local.edh_trust_list_hits) == 0
    error_message = "Bundle step OP-N9: ${join("; ", local.edh_trust_list_hits)}. That EDH cluster's security groups trust PAI hosts. Remove the entry with the OP-N9 command, then plan again."
  }
}

check "op_n8_clients_prefix_list" {
  assert {
    condition     = length(var.edh_clients_prefix_list_entries) == 0 || length(local.clients_entries_missing) == 0
    error_message = "Bundle step OP-N8 pending: ${join(", ", local.clients_entries_missing)} not yet in ${var.edh_cluster_id}-Clients-IP_V4."
  }
}

check "op_c1_portal_certificate" {
  assert {
    condition     = !local.edh_portal_default_name
    error_message = "Bundle step OP-C1 (recommended): the EDH portal still uses the load balancer's own DNS name and EDH's default self-signed certificate. Until the portal has a trusted certificate, every user pins it: pai edh admin tls-pin --from-acm ${coalesce(local.edh_portal_certificate_arn, "<certificate ARN of the portal's HTTPS listener>")}."
  }
}

check "secondary_cidr_association_rules" {
  assert {
    condition     = var.pai_secondary_cidr == null || !local.pai_in_edh_vpc || local.pai_cidr_rfc1918_compatible
    error_message = "AWS will probably refuse to associate ${coalesce(var.pai_secondary_cidr, "-")} (OP-N1): a VPC whose primary CIDR is in one RFC 1918 range accepts secondary blocks from the same range, from 100.64.0.0/10 or from a publicly routable range, not from another RFC 1918 range."
  }
}

check "budget_alerts" {
  assert {
    condition     = local.budget_has_subscribers
    error_message = "The budgets have no alert subscribers: set budget_alert_emails or budget_alert_sns_topic_arn to be told at 50, 80 and 100 percent."
  }
}

check "peered_request_accepted" {
  assert {
    condition     = local.pai_in_edh_vpc || try(aws_vpc_peering_connection.edh[0].accept_status, "") == "active"
    error_message = "Bundle step OP-P1 pending: the peering request ${try(aws_vpc_peering_connection.edh[0].id, "-")} is not accepted yet (one-time setup)."
  }
}

locals {
  # PAI CIDRs that must never appear in an EDH trusted-VPC list: the secondary CIDR (edh_vpc) or every CIDR of
  # the Foundation VPC (peered). An installer entry is a whole CIDR association and an entry added by hand may be
  # wider (10.0.0.0/8), so the test is an overlap, not an equality.
  pai_cidrs_for_trust = local.pai_in_edh_vpc ? compact([var.pai_secondary_cidr]) : local.pai_vpc_cidrs

  edh_trust_list_hits = flatten([
    for id, pl in data.aws_ec2_managed_prefix_list.edh_vpc_trust : [
      for e in pl.entries : "${pl.name} (${id}) contains ${e.cidr}" if anytrue([
        for c in local.pai_cidrs_for_trust :
        cidrsubnet("${cidrhost(c, 0)}/${min(tonumber(split("/", c)[1]), tonumber(split("/", e.cidr)[1]))}", 0, 0) ==
        cidrsubnet("${cidrhost(e.cidr, 0)}/${min(tonumber(split("/", c)[1]), tonumber(split("/", e.cidr)[1]))}", 0, 0)
      ])
    ]
  ])

  clients_prefix_list_id      = try(data.aws_ec2_managed_prefix_list.edh_clients[0].id, null)
  clients_prefix_list_entries = try([for e in data.aws_ec2_managed_prefix_list.edh_clients[0].entries : e.cidr], [])
  clients_entries_missing     = [for e in var.edh_clients_prefix_list_entries : e.cidr if !contains(local.clients_prefix_list_entries, e.cidr)]

  rfc1918 = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
  # The RFC 1918 range of a CIDR, or "" when it is not in one.
  pai_cidr_rfc1918 = var.pai_secondary_cidr == null ? "" : try(one([
    for r in local.rfc1918 : r
    if tonumber(split("/", var.pai_secondary_cidr)[1]) >= tonumber(split("/", r)[1]) && cidrsubnet("${cidrhost(var.pai_secondary_cidr, 0)}/${split("/", r)[1]}", 0, 0) == r
  ]), "")
  edh_primary_cidr = try(data.aws_vpc.edh[0].cidr_block, null)
  edh_primary_rfc1918 = local.edh_primary_cidr == null ? "" : try(one([
    for r in local.rfc1918 : r
    if tonumber(split("/", local.edh_primary_cidr)[1]) >= tonumber(split("/", r)[1]) && cidrsubnet("${cidrhost(local.edh_primary_cidr, 0)}/${split("/", r)[1]}", 0, 0) == r
  ]), "")
  pai_cidr_rfc1918_compatible = local.pai_cidr_rfc1918 == "" || local.edh_primary_rfc1918 == "" || local.pai_cidr_rfc1918 == local.edh_primary_rfc1918
}
