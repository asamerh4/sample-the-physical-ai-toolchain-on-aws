# Step OP-N8: client CIDRs for EDH's <cluster_id>-Clients-IP_V4 prefix list (validated: never 0.0.0.0/0).

data "aws_ec2_managed_prefix_list" "clients" {
  count = var.clients_prefix_list == null ? 0 : 1
  id    = var.clients_prefix_list.id
}

locals {
  # Entries of the list that this root does not manage: after the first apply, the list already holds this root's
  # own entries, which must not be counted twice (the size check stays true on every later plan).
  clients_foreign_entries = var.clients_prefix_list == null ? [] : [
    for e in data.aws_ec2_managed_prefix_list.clients[0].entries : e
    if !contains([for x in var.clients_prefix_list.entries : x.cidr], e.cidr)
  ]
}

resource "aws_ec2_managed_prefix_list_entry" "clients" {
  for_each = var.clients_prefix_list == null ? {} : { for e in var.clients_prefix_list.entries : e.cidr => e }

  prefix_list_id = var.clients_prefix_list.id
  cidr           = each.value.cidr
  description    = each.value.description

  lifecycle {
    precondition {
      condition     = data.aws_ec2_managed_prefix_list.clients[0].name == "${var.edh_cluster_id}-Clients-IP_V4"
      error_message = "Step OP-N8: ${var.clients_prefix_list.id} is not ${var.edh_cluster_id}-Clients-IP_V4."
    }
    precondition {
      condition     = length(local.clients_foreign_entries) + length(var.clients_prefix_list.entries) <= data.aws_ec2_managed_prefix_list.clients[0].max_entries
      error_message = "Step OP-N8: the new entries do not fit into ${var.edh_cluster_id}-Clients-IP_V4 (at most ${data.aws_ec2_managed_prefix_list.clients[0].max_entries} entries)."
    }
  }

  depends_on = [terraform_data.bundle_matches_cluster]
}
