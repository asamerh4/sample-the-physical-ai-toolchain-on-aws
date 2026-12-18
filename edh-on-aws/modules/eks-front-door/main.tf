# =============================================================================
# EKS front door for EDH: makes one PAI EKS cluster able to run the GPU Jobs that EDH's "Amazon EKS Containers"
# feature submits, with PAI-owned objects only. Nothing here is written to EDH; EDH's controller role is named only
# as the principal of an access entry on this PAI cluster.
#
#   access entry      EDH's controller role, type STANDARD, Kubernetes group pai-edh-submitters, NO access policy
#   namespace         edh-jobs (Pod Security baseline enforced, restricted warned), default service account
#                     without a token, the job service account pai-edh-job without a token
#   RBAC              a Role with exactly what EDH calls (jobs: create, get, list, delete; pods: list), bound to
#                     the group; optionally a read-only role for engineers' own access entries
#   limits            ResourceQuota (GPU quota 0 is the kill switch), LimitRange, PriorityClass that never preempts
#   network           NetworkPolicy: no ingress; egress to cluster DNS, the Pod Identity agent and TCP 443 on public
#                     addresses only (every private, shared, link-local and VPC range excepted)
#   identity          one IAM role through EKS Pod Identity: read the configured S3 prefixes, write only under
#                     each profile's output prefix and (with the catalog) its own run records; no delete, no Secrets
#                     Manager, no ECR
#   admission         MutatingAdmissionPolicy and ValidatingAdmissionPolicy that complete and guard EDH's Job
#                     (rendered by ./job-shape; native Kubernetes admission, Kubernetes 1.36 or later)
#   metadata          /<project_name>/edh/eks/<cluster_name> (ready = true), read by the cluster's own root before
#                     it sets EDH's visibility tag, and by `pai edh init` and the doctor
#
# Apply order (one state per cluster, root edh-on-aws/eks): the cluster's own root prepares the cluster (a
# supported version, the Pod Identity agent, NetworkPolicy enforcement in the VPC CNI, the EDH node pool, the API
# path from EDH's controller), then this module, then the cluster's own root sets the visibility tag.
# =============================================================================

data "aws_eks_cluster" "this" {
  name = var.cluster_name
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_vpc" "cluster" {
  id = data.aws_eks_cluster.this.vpc_config[0].vpc_id
}

data "aws_ec2_instance_type" "pool" {
  for_each = toset(flatten([for p in values(var.gpu_pools) : p.instance_types]))

  instance_type = each.value
}

locals {
  submitter_group = "pai-edh-submitters"
  viewer_group    = "pai-edh-viewers"
  service_account = "pai-edh-job"
  priority_class  = "pai-edh-jobs"
  name_prefix     = var.name_prefix != null ? var.name_prefix : "pai-${var.environment}-"

  # --- the cluster (read only)
  cluster    = data.aws_eks_cluster.this
  region     = split(":", local.cluster.arn)[3]
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  dns_suffix = data.aws_partition.current.dns_suffix
  registry   = "${local.account_id}.dkr.ecr.${local.region}.${local.dns_suffix}"

  k8s_version       = [for v in split(".", local.cluster.version) : tonumber(v)]
  k8s_at_least_1_36 = local.k8s_version[0] > 1 || (local.k8s_version[0] == 1 && local.k8s_version[1] >= 36)
  auth_mode         = try(local.cluster.access_config[0].authentication_mode, "CONFIG_MAP")
  ip_family         = try(local.cluster.kubernetes_network_config[0].ip_family, "ipv4")
  service_cidr      = try(local.cluster.kubernetes_network_config[0].service_ipv4_cidr, "")
  private_endpoint  = local.cluster.vpc_config[0].endpoint_private_access
  public_cidrs      = local.cluster.vpc_config[0].endpoint_public_access ? tolist(local.cluster.vpc_config[0].public_access_cidrs) : []
  open_to_internet  = anytrue([for c in local.public_cidrs : tonumber(split("/", c)[1]) == 0])

  # --- the pools (read only: EC2's description of each instance type)
  type_info = {
    for t, d in data.aws_ec2_instance_type.pool : t => {
      gpus       = length(d.gpus) == 0 ? 0 : sum([for g in d.gpus : g.count])
      vcpus      = d.default_vcpus
      memory_gib = floor(d.memory_size / 1024)
      x86_64     = contains(d.supported_architectures, "x86_64")
    }
  }
  pool_gpu_counts = { for k, p in var.gpu_pools : k => distinct([for t in p.instance_types : local.type_info[t].gpus]) }
  # -1 marks a pool whose instance types differ in GPU count; a precondition refuses it.
  pool_gpus           = { for k, counts in local.pool_gpu_counts : k => length(counts) == 1 ? counts[0] : -1 }
  pool_min_vcpus      = { for k, p in var.gpu_pools : k => min([for t in p.instance_types : local.type_info[t].vcpus]...) }
  pool_max_vcpus      = { for k, p in var.gpu_pools : k => max([for t in p.instance_types : local.type_info[t].vcpus]...) }
  pool_min_memory_gib = { for k, p in var.gpu_pools : k => min([for t in p.instance_types : local.type_info[t].memory_gib]...) }
  pool_max_memory_gib = { for k, p in var.gpu_pools : k => max([for t in p.instance_types : local.type_info[t].memory_gib]...) }

  max_cpu           = var.limits.max_cpu != null ? var.limits.max_cpu : max(values(local.pool_max_vcpus)...)
  max_memory_gib    = var.limits.max_memory_gib != null ? var.limits.max_memory_gib : max(values(local.pool_max_memory_gib)...)
  max_gpus_per_node = max([for k, g in local.pool_gpus : g]...)
  max_scratch_gib   = max(concat([var.default_ephemeral_storage_gib], [for p in values(var.profiles) : p.scratch_gib])...)

  quota_gpus = var.quota.gpus != null ? var.quota.gpus : sum([for k, p in var.gpu_pools : p.max_nodes * max(local.pool_gpus[k], 0)])
  quota = {
    gpus       = local.quota_gpus
    cpu        = var.quota.cpu != null ? var.quota.cpu : sum([for k, p in var.gpu_pools : p.max_nodes * local.pool_max_vcpus[k]])
    memory_gib = var.quota.memory_gib != null ? var.quota.memory_gib : sum([for k, p in var.gpu_pools : p.max_nodes * local.pool_max_memory_gib[k]])
    jobs       = var.quota.jobs
    pods       = var.quota.pods != null ? var.quota.pods : max(10, 2 * local.quota_gpus)
  }

  # --- profile checks that need the cluster or the instance types
  profile_problems = flatten([
    for id, p in var.profiles : concat(
      startswith(p.image, "${local.registry}/") ? [] : ["${id}: the image is not in this account's ECR in ${local.region} (${local.registry})"],
      local.pool_gpus[p.pool] >= p.gpus ? [] : ["${id}: ${p.gpus} GPU(s), but the nodes of pool ${p.pool} have ${local.pool_gpus[p.pool]}"],
      p.cpu <= local.pool_min_vcpus[p.pool] - 1 ? [] : ["${id}: cpu ${p.cpu} does not fit the smallest instance type of pool ${p.pool} (${local.pool_min_vcpus[p.pool]} vCPUs, one is left to the node)"],
      p.memory_gib <= floor(local.pool_min_memory_gib[p.pool] * 0.9) ? [] : ["${id}: memory_gib ${p.memory_gib} does not fit the smallest instance type of pool ${p.pool} (${local.pool_min_memory_gib[p.pool]} GiB, of which 10 % stay with the node)"],
      p.cpu <= local.max_cpu && p.memory_gib <= local.max_memory_gib ? [] : ["${id}: cpu or memory above limits (${local.max_cpu} vCPUs, ${local.max_memory_gib} GiB)"],
    )
  ])
  pool_problems = flatten([
    for k, p in var.gpu_pools : concat(
      local.pool_gpus[k] >= 1 ? [] : ["${k}: the instance types must all have the same number of GPUs, at least one (${join(", ", [for t in p.instance_types : "${t}: ${local.type_info[t].gpus}"])})"],
      alltrue([for t in p.instance_types : local.type_info[t].x86_64]) ? [] : ["${k}: every instance type must support x86_64 (the PAI job images are linux/amd64)"],
    )
  ])

  # --- network: TCP 443 to public addresses only
  special_ranges = ["10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"]
  vpc_cidrs      = [for a in data.aws_vpc.cluster.cidr_block_associations : a.cidr_block if a.state == "associated"]
  egress_except  = sort(distinct(concat(local.special_ranges, local.vpc_cidrs, compact([local.service_cidr]), var.egress_except_cidrs)))

  # --- identity
  role_name_full = "${local.name_prefix}edh-eks-${var.cluster_name}-job"
  job_role_name  = length(local.role_name_full) <= 64 ? local.role_name_full : "${local.name_prefix}edh-eks-${substr(sha256(var.cluster_name), 0, 12)}-job"

  tags = merge(var.tags, {
    Project     = var.project_name
    Environment = var.environment
    Component   = "edh-eks-front-door"
  })
  k8s_labels = {
    "app.kubernetes.io/managed-by" = "terraform"
    "app.kubernetes.io/part-of"    = "pai-edh-front-door"
  }
}

# Holder of the preconditions that need the cluster: they stop the plan with a message that names what is wrong.
resource "terraform_data" "contract" {
  input = var.cluster_name

  lifecycle {
    precondition {
      condition     = local.k8s_at_least_1_36
      error_message = "Cluster ${var.cluster_name} runs Kubernetes ${local.cluster.version}. The front door needs 1.36 or later (MutatingAdmissionPolicy is stable and enabled from 1.36). Upgrade the cluster in its own root first."
    }
    precondition {
      condition     = local.private_endpoint
      error_message = "Cluster ${var.cluster_name} has no private API endpoint. EDH's controller reaches the API privately: turn on private endpoint access in the cluster's own root."
    }
    precondition {
      condition     = !local.open_to_internet
      error_message = "The public API endpoint of ${var.cluster_name} is open to every address (0.0.0.0/0 or ::/0). Restrict it to the administrators' CIDRs, or turn it off, in the cluster's own root."
    }
    precondition {
      condition     = local.auth_mode != "CONFIG_MAP"
      error_message = "Cluster ${var.cluster_name} uses authentication mode CONFIG_MAP; access entries need API or API_AND_CONFIG_MAP (API is recommended)."
    }
    precondition {
      condition     = local.ip_family == "ipv4"
      error_message = "Cluster ${var.cluster_name} uses IP family ${local.ip_family}; the front door's network policy is written for IPv4 clusters."
    }
    precondition {
      condition     = alltrue([for a in var.edh_controller_role_arns : split(":", a)[4] == local.account_id])
      error_message = "Every EDH controller role must be in this account (${local.account_id}): EDH and PAI share one account and Region."
    }
    precondition {
      condition     = length(local.pool_problems) == 0
      error_message = "GPU pools: ${join("; ", local.pool_problems)}."
    }
    precondition {
      condition     = length(local.profile_problems) == 0
      error_message = "Job profiles: ${join("; ", local.profile_problems)}."
    }
  }
}

module "job_shape" {
  source = "./job-shape"

  namespace            = var.namespace
  submitter_group      = local.submitter_group
  service_account_name = local.service_account
  priority_class_name  = local.priority_class
  edh_cluster_ids      = var.edh_cluster_ids
  region               = local.region
  pools                = { for k, p in var.gpu_pools : k => p.instance_types }
  profiles             = var.profiles
  limits               = { max_cpu = local.max_cpu, max_memory_gib = local.max_memory_gib }
  max_job_seconds      = var.max_job_seconds
  job_ttl_seconds      = var.job_ttl_seconds
  outputs              = { bucket = var.outputs.bucket, prefix = var.outputs.prefix }
}
