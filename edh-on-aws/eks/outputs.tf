output "namespace" {
  description = "Namespace EDH users type into the launch form (\"EKS Namespace\")."
  value       = one(module.front_door[*].namespace)
}

output "metadata_parameter" {
  description = "The front door's metadata (ready = true). The cluster's own root reads it before it sets EDH's visibility tag."
  value       = one(module.front_door[*].metadata_parameter)
}

output "edh_cluster_ids" {
  description = "EDH cluster ids served; set the same list as edh_cluster_ids in the cluster's own root to make the cluster visible."
  value       = local.edh_cluster_ids
}

output "job_role_arn" {
  description = "IAM role of EDH job pods."
  value       = one(module.front_door[*].job_role_arn)
}

output "pools" {
  description = "EDH node pools with their GPUs per node."
  value       = one(module.front_door[*].pools)
}

output "profiles" {
  description = "Job profile ids, with the image the EDH portal launches for each (tag, or digest when there is no tag)."
  value       = { for id, p in coalesce(one(module.front_door[*].profiles), {}) : id => p.tag_uri != "" ? p.tag_uri : p.image }
}

output "quota" {
  description = "Effective namespace quota (gpus = 0 is the kill switch)."
  value       = one(module.front_door[*].quota)
}
