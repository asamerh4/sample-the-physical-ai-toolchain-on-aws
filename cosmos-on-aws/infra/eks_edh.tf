# =============================================================================
# EKS: PREPARING THE COSMOS CLUSTER FOR THE EDH FRONT DOOR (opt-in; nothing changes by default)
# =============================================================================
#
# The EKS front door (edh-on-aws/eks) lets EDH's "Amazon EKS Containers" run PAI GPU jobs on this cluster. This
# root keeps what belongs to the cluster itself:
#
#   eks_edh_node_groups   dedicated EDH node pools: label pai.edh/pool=<pool>, taints pai.edh/dedicated and
#                         nvidia.com/gpu, the labels the NVIDIA device plugin (nvidia.com/gpu.present) and the
#                         Cluster Autoscaler (k8s.amazonaws.com/accelerator) need, IMDSv2 with hop limit 1, and
#                         node-template tags on the Auto Scaling group so the pool scales from zero with its real
#                         GPU count. The device plugin also tolerates pai.edh/dedicated (eks.tf). EDH pods land
#                         only there (the front door's admission policy sets the pool selector); the taint keeps
#                         Cosmos's own pods off.
#   Pod Identity agent    the eks-pod-identity-agent add-on, through which EDH job pods get their AWS role
#   network policies      NetworkPolicy enforcement in the VPC CNI (enableNetworkPolicy), for the job namespace
#   edh_cluster_ids       EDH's visibility tag edh:visibility:<cluster_id>=true, set LAST: the plan refuses it until
#                         edh-on-aws/eks has written /<project_name>/edh/eks/<cluster> with ready = true for the
#                         same EDH cluster ids.
#
# The API path from EDH's controller: with the private endpoint, add EDH's controller security group (EDH publishes
# its id as ControllerSecurityGroup in its configuration) to eks_cluster_api_ingress_security_group_ids. Whoever
# installs EDH and PAI reads that id once; this root never reads EDH's configuration.

variable "eks_edh_node_groups" {
  description = "EDH node pools for the EKS front door, keyed by pool name (lowercase letters and digits, at most 10). Each becomes a managed node group cosmos3-edh-<pool> that scales from min_size (default 0) to max_size, the spend cap. Use single-GPU sizes of the GPU families you choose. Empty (default): no EDH pool."
  type = map(object({
    instance_types = list(string)
    max_size       = number
    min_size       = optional(number, 0)
    volume_size_gb = optional(number, 200)
    subnet_ids     = optional(list(string))
    accelerator    = optional(string)
  }))
  default = {}
  validation {
    condition = alltrue([
      for k, g in var.eks_edh_node_groups : can(regex("^[a-z][a-z0-9]{0,9}$", k)) && length(g.instance_types) >= 1 &&
      floor(g.max_size) == g.max_size && g.max_size >= 1 && g.max_size <= 100 &&
      floor(g.min_size) == g.min_size && g.min_size >= 0 && g.min_size <= g.max_size &&
      g.volume_size_gb >= 50 && g.volume_size_gb <= 16384 &&
      (g.accelerator == null ? true : can(regex("^[a-z0-9]([-a-z0-9.]{0,61}[a-z0-9])?$", g.accelerator)))
    ])
    error_message = "eks_edh_node_groups: pool names are 1 to 10 lowercase letters and digits; at least one instance type; max_size 1 to 100; min_size 0 to max_size; volume_size_gb 50 to 16384; accelerator a label value."
  }
}

variable "edh_cluster_ids" {
  description = "EDH cluster ids that may see this cluster (tag edh:visibility:<cluster_id>=true). Leave [] until edh-on-aws/eks has been applied for this cluster: the plan refuses the tag without the front door's ready metadata. Remove the ids first when tearing the front door down."
  type        = list(string)
  default     = []
  validation {
    condition     = length(var.edh_cluster_ids) <= 2 && alltrue([for id in var.edh_cluster_ids : can(regex("^edh-[A-Za-z0-9]{1,11}$", id))])
    error_message = "edh_cluster_ids holds at most two EDH cluster ids of the form edh-<1 to 11 letters or digits> (two only during an EDH blue/green overlap)."
  }
}

variable "eks_enable_pod_identity_agent" {
  description = "Install the eks-pod-identity-agent add-on. null (default): on when eks_edh_node_groups is not empty."
  type        = bool
  default     = null
}

variable "vpc_cni_enable_network_policy" {
  description = "Turn on NetworkPolicy enforcement in the VPC CNI add-on (enableNetworkPolicy). null (default): on when eks_edh_node_groups is not empty."
  type        = bool
  default     = null
}

# GPU description of each EDH pool's first instance type (read only): the GPU count for the autoscaler's node
# template and the accelerator label.
data "aws_ec2_instance_type" "eks_edh" {
  for_each = var.enable_eks_cluster ? { for k, g in var.eks_edh_node_groups : k => g.instance_types[0] } : {}

  instance_type = each.value

  lifecycle {
    postcondition {
      condition     = length(self.gpus) > 0
      error_message = "EDH pool ${each.key}: ${each.value} has no GPU. EDH pools are GPU pools."
    }
  }
}

# The front door's metadata, read before the visibility tag is set. A non-recursive by-path read: a missing
# parameter is no error, and the postcondition says what to apply first.
data "aws_ssm_parameters_by_path" "eks_edh_front_door" {
  count = var.enable_eks_cluster && length(var.edh_cluster_ids) > 0 ? 1 : 0

  path            = "/${var.project_name}/edh/eks"
  recursive       = false
  with_decryption = false

  lifecycle {
    postcondition {
      condition = (
        try(jsondecode(nonsensitive(self.values[index(self.names, local.eks_edh_metadata_name)])).ready, false) == true &&
        length(setsubtract(var.edh_cluster_ids, try(jsondecode(nonsensitive(self.values[index(self.names, local.eks_edh_metadata_name)])).edh_cluster_ids, []))) == 0
      )
      error_message = "EDH's visibility tag needs a ready EKS front door first: apply edh-on-aws/eks for ${local.prefix}-${var.eks_cluster_name} with the same EDH cluster ids (it writes ${local.eks_edh_metadata_name} with ready = true), then apply this root again."
    }
  }
}

locals {
  eks_edh_metadata_name = "/${var.project_name}/edh/eks/${local.prefix}-${var.eks_cluster_name}"
  eks_edh_enabled       = var.enable_eks_cluster && length(var.eks_edh_node_groups) > 0

  eks_edh_gpus = { for k, d in data.aws_ec2_instance_type.eks_edh : k => length(d.gpus) == 0 ? 0 : sum([for g in d.gpus : g.count]) }
  eks_edh_accelerator = {
    for k, g in var.eks_edh_node_groups : k => (g.accelerator != null ? g.accelerator :
    try("nvidia-${trim(lower(replace(one([for gpu in data.aws_ec2_instance_type.eks_edh[k].gpus : gpu.name]), "/[^A-Za-z0-9]+/", "-")), "-")}", "nvidia-gpu"))
  }

  # Merged into the cluster's managed node groups (eks.tf). Taints keep every other pod off; the labels serve the
  # front door's pool selector, the device plugin's node selector and the autoscaler's GPU handling.
  eks_edh_node_groups = {
    for k, g in var.eks_edh_node_groups : "edh-${k}" => {
      name           = "cosmos3-edh-${k}"
      instance_types = g.instance_types
      capacity_type  = "ON_DEMAND"
      ami_type       = "AL2023_x86_64_NVIDIA"
      min_size       = g.min_size
      max_size       = g.max_size
      desired_size   = g.min_size
      subnet_ids     = g.subnet_ids != null ? g.subnet_ids : local.eks_private_subnet_ids

      labels = {
        "pai.edh/pool"                  = k
        "nvidia.com/gpu.present"        = "true"
        "k8s.amazonaws.com/accelerator" = local.eks_edh_accelerator[k]
      }
      taints = {
        dedicated = { key = "pai.edh/dedicated", value = "true", effect = "NO_SCHEDULE" }
        gpu       = { key = "nvidia.com/gpu", value = "true", effect = "NO_SCHEDULE" }
      }
      # Pods cannot reach the instance metadata service (the role of EDH jobs comes from EKS Pod Identity).
      metadata_options = { http_endpoint = "enabled", http_tokens = "required", http_put_response_hop_limit = 1 }

      block_device_mappings = {
        xvda = {
          device_name = "/dev/xvda"
          ebs = {
            volume_size           = g.volume_size_gb
            volume_type           = "gp3"
            encrypted             = true
            delete_on_termination = true
          }
        }
      }
    }
  }

  eks_pod_identity_agent           = coalesce(var.eks_enable_pod_identity_agent, length(var.eks_edh_node_groups) > 0)
  eks_vpc_cni_network_policy       = coalesce(var.vpc_cni_enable_network_policy, length(var.eks_edh_node_groups) > 0)
  eks_edh_cluster_addons           = local.eks_pod_identity_agent ? { eks-pod-identity-agent = { most_recent = true, before_compute = true } } : {}
  eks_vpc_cni_configuration_values = local.eks_vpc_cni_network_policy ? jsonencode({ enableNetworkPolicy = "true" }) : null

  eks_edh_visibility_tags = { for id in var.edh_cluster_ids : "edh:visibility:${id}" => "true" }

  # Node-template tags for scale from zero. EKS does not copy node-group tags to the Auto Scaling group, so they are
  # written to the group itself, with the GPU count of the pool's instance type.
  eks_edh_template_tags = merge([
    for k, g in var.eks_edh_node_groups : {
      "${k}/label/pai.edh/pool"                  = { pool = k, key = "label/pai.edh/pool", value = k }
      "${k}/label/nvidia.com/gpu.present"        = { pool = k, key = "label/nvidia.com/gpu.present", value = "true" }
      "${k}/label/k8s.amazonaws.com/accelerator" = { pool = k, key = "label/k8s.amazonaws.com/accelerator", value = local.eks_edh_accelerator[k] }
      "${k}/taint/pai.edh/dedicated"             = { pool = k, key = "taint/pai.edh/dedicated", value = "true:NoSchedule" }
      "${k}/taint/nvidia.com/gpu"                = { pool = k, key = "taint/nvidia.com/gpu", value = "true:NoSchedule" }
      "${k}/resources/nvidia.com/gpu"            = { pool = k, key = "resources/nvidia.com/gpu", value = tostring(lookup(local.eks_edh_gpus, k, 0)) }
      "${k}/resources/ephemeral-storage"         = { pool = k, key = "resources/ephemeral-storage", value = "${floor(g.volume_size_gb * 0.9)}Gi" }
    }
  ]...)
}

resource "aws_autoscaling_group_tag" "eks_edh_node_template" {
  for_each = local.eks_edh_enabled ? local.eks_edh_template_tags : {}

  autoscaling_group_name = module.cosmos3_eks[0].eks_managed_node_groups["edh-${each.value.pool}"].node_group_autoscaling_group_names[0]

  tag {
    key                 = "k8s.io/cluster-autoscaler/node-template/${each.value.key}"
    value               = each.value.value
    propagate_at_launch = false
  }
}

# What this cluster offers EDH, for `pai edh init` and the doctor (non-secret).
resource "aws_ssm_parameter" "eks_scheduling" {
  count = local.eks_edh_enabled ? 1 : 0

  name        = "/${var.project_name}/scheduling/eks/${local.prefix}-${var.eks_cluster_name}"
  description = "Cosmos EKS cluster prepared for the EDH front door (cosmos-on-aws/infra)."
  type        = "String"
  value = jsonencode({
    schema              = "pai-scheduling-eks/1"
    component           = "cosmos"
    cluster             = "${local.prefix}-${var.eks_cluster_name}"
    kubernetes_version  = var.eks_kubernetes_version
    front_door_metadata = local.eks_edh_metadata_name
    edh_pools = {
      for k, g in var.eks_edh_node_groups : k => {
        instance_types = g.instance_types
        max_nodes      = g.max_size
        gpus_per_node  = lookup(local.eks_edh_gpus, k, 0)
      }
    }
  })

  tags = {
    Project     = var.project_name
    Environment = var.environment
    Component   = "cosmos3-eks"
  }
}
