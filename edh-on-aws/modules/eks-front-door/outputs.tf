output "namespace" {
  description = "Namespace that EDH users name in the launch form and that `pai edh eks` always sends."
  value       = kubernetes_namespace_v1.jobs.metadata[0].name
}

output "submitter_group" {
  description = "Kubernetes group of EDH's controller role (from its access entry)."
  value       = local.submitter_group
}

output "service_account" {
  description = "Service account every EDH job pod runs as."
  value       = kubernetes_service_account_v1.job.metadata[0].name
}

output "job_role_arn" {
  description = "IAM role of EDH job pods (EKS Pod Identity)."
  value       = aws_iam_role.job.arn
}

output "access_entry_principals" {
  description = "Principals with an access entry made by the front door: EDH's controller roles and the optional viewers."
  value = {
    edh_controller = sort(keys(aws_eks_access_entry.edh_controller))
    viewer         = sort(keys(aws_eks_access_entry.viewer))
  }
}

output "metadata_parameter" {
  description = "SSM parameter with the front door's metadata (ready = true once applied)."
  value       = aws_ssm_parameter.front_door.name
}

output "admission_policies" {
  description = "Names of the cluster-scoped admission policies."
  value       = { mutating = "pai-edh-job-shape", validating = "pai-edh-job-guard" }
}

output "profiles" {
  description = "The job profiles as the policies carry them."
  value       = module.job_shape.profiles
}

output "pools" {
  description = "Node pools with their GPUs per node, as derived from the instance types."
  value       = { for k, p in var.gpu_pools : k => { instance_types = p.instance_types, gpus_per_node = local.pool_gpus[k], max_nodes = p.max_nodes } }
}

output "quota" {
  description = "Effective namespace quota (gpus = 0 is the kill switch)."
  value       = local.quota
}

output "egress_except_cidrs" {
  description = "IPv4 ranges job pods cannot reach on TCP 443 (private, shared, link-local, the VPC's and the service range)."
  value       = local.egress_except
}
