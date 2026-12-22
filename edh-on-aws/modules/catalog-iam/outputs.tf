output "policies" {
  description = "Per entry, the IAM policy document (JSON) of its role."
  value = {
    for id in local.ids : id => jsonencode({ Version = "2012-10-17", Statement = local.statements["entry:${id}"] })
  }
}

output "statements" {
  description = "Per entry, the statements of its policy (for tests and reviews)."
  value       = { for id in local.ids : id => local.statements["entry:${id}"] }
}

output "union_policy" {
  description = "One IAM policy document (JSON) for all entry_ids together, for a role that serves several entries (the EKS job namespace's service account). null without entries."
  value       = length(local.ids) == 0 ? null : jsonencode({ Version = "2012-10-17", Statement = local.statements["union"] })
}

output "producers" {
  description = "Per entry, the entries whose outputs its inputs may read (in the outputs bucket)."
  value       = { for id in local.ids : id => local.producers[id] }
}
