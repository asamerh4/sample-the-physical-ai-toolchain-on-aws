output "applied_bundle_digest" {
  description = "Report this digest (and the revision) back to the PAI administrator."
  value       = var.bundle_digest
}

output "applied_bundle_revision" {
  description = "Revision of the applied bundle."
  value       = var.bundle_revision
}

output "cidr_association_id" {
  description = "Association id of the PAI secondary CIDR (step OP-N1)."
  value       = try(aws_vpc_ipv4_cidr_block_association.pai[0].id, null)
}

output "policy_attachments" {
  description = "PAI policies attached to EDH roles by this root (steps OP-I1 to OP-I4)."
  value       = sort(keys(aws_iam_role_policy_attachment.pai))
}

output "clients_prefix_list_entries" {
  description = "Client CIDRs added to EDH's Clients prefix list (step OP-N8)."
  value       = sort(keys(aws_ec2_managed_prefix_list_entry.clients))
}
