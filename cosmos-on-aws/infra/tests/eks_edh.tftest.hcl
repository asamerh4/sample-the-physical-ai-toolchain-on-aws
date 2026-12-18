# The cluster's API endpoint input and the opt-in preparation for the EDH front door (eks_edh.tf). Run with
# `terraform test` from cosmos-on-aws/infra. Every provider is mocked: no AWS credentials, nothing is created. The
# runs prove which values the root passes and which inputs it refuses; they do not prove that EKS accepts them.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:role/test"
      user_id    = "AIDTEST"
    }
  }
  mock_data "aws_subnet" {
    defaults = {
      id                = "subnet-1aaaaaaaaaaaaaaa1"
      availability_zone = "eu-west-1a"
    }
  }
  mock_data "aws_ec2_instance_type" {
    defaults = {
      gpus = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
    }
  }
}

mock_provider "helm" {}

mock_provider "kubernetes" {}

override_module {
  target = module.cosmos3_eks
  outputs = {
    cluster_name                       = "physical-ai-dev-cosmos3"
    cluster_endpoint                   = "https://example.eks.amazonaws.com"
    cluster_certificate_authority_data = base64encode("dummy")
    oidc_provider_arn                  = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.eu-west-1.amazonaws.com/id/TEST"
    eks_managed_node_groups = {
      "edh-gpu" = { node_group_autoscaling_group_names = ["eks-cosmos3-edh-gpu-example"] }
    }
  }
}

override_module {
  target  = module.ebs_csi_irsa
  outputs = { iam_role_arn = "arn:aws:iam::123456789012:role/test-ebs-csi" }
}

override_module {
  target  = module.cosmos3_pod_irsa
  outputs = { iam_role_arn = "arn:aws:iam::123456789012:role/test-pod" }
}

override_module {
  target  = module.cluster_autoscaler_irsa
  outputs = { iam_role_arn = "arn:aws:iam::123456789012:role/test-autoscaler" }
}

variables {
  aws_region          = "eu-west-1"
  vpc_id              = "vpc-1aaaaaaaaaaaaaaa0"
  private_subnet_ids  = ["subnet-1aaaaaaaaaaaaaaa1"]
  enable_image_builds = false
}

# ---------------------------------------------------------------------------- the API endpoint input

run "endpoint_input_is_required_with_the_cluster" {
  command = plan

  variables {
    enable_eks_cluster = true
  }

  expect_failures = [data.aws_caller_identity.current]
}

run "endpoint_input_is_not_needed_without_the_cluster" {
  command = plan

  variables {
    enable_eks_cluster = false
  }

  assert {
    condition     = local.eks_public_endpoint == false
    error_message = "Without the cluster nothing is asked for and nothing is public."
  }
}

run "empty_list_is_a_private_only_endpoint" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
  }

  assert {
    condition     = local.eks_public_endpoint == false
    error_message = "[] turns the public endpoint off."
  }
}

run "listed_cidrs_restrict_the_public_endpoint" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = ["198.51.100.0/24", "2001:db8::/32"]
  }

  assert {
    condition     = local.eks_public_endpoint == true
    error_message = "Listed CIDRs turn the public endpoint on for them only."
  }
}

run "every_ipv4_address_is_refused" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = ["0.0.0.0/0"]
  }

  expect_failures = [var.eks_endpoint_public_access_cidrs]
}

run "every_ipv6_address_is_refused" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = ["::/0"]
  }

  expect_failures = [var.eks_endpoint_public_access_cidrs]
}

run "cidr_not_in_network_form_is_refused" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = ["198.51.100.7/24"]
  }

  expect_failures = [var.eks_endpoint_public_access_cidrs]
}

# ------------------------------------------------------------------------- the EDH front door (opt-in)

run "defaults_leave_the_cluster_unchanged" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
  }

  assert {
    condition = (
      length(local.eks_edh_node_groups) == 0 && length(local.eks_edh_cluster_addons) == 0 &&
      local.eks_vpc_cni_configuration_values == null && length(local.eks_edh_visibility_tags) == 0 &&
      length(aws_autoscaling_group_tag.eks_edh_node_template) == 0 && length(aws_ssm_parameter.eks_scheduling) == 0 &&
      !contains([for s in helm_release.nvidia_device_plugin[0].set : s.name], "tolerations[1].key")
    )
    error_message = "Without EDH pools: no extra node group, add-on, CNI setting, tag, parameter or device plugin toleration."
  }
}

run "edh_pool_is_prepared" {
  command = plan

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
    eks_edh_node_groups              = { gpu = { instance_types = ["g6e.4xlarge"], max_size = 2 } }
  }

  assert {
    condition = (
      local.eks_edh_node_groups["edh-gpu"].labels == {
        "pai.edh/pool" = "gpu", "nvidia.com/gpu.present" = "true", "k8s.amazonaws.com/accelerator" = "nvidia-l40s"
      } &&
      local.eks_edh_node_groups["edh-gpu"].taints.dedicated == { key = "pai.edh/dedicated", value = "true", effect = "NO_SCHEDULE" } &&
      local.eks_edh_node_groups["edh-gpu"].taints.gpu == { key = "nvidia.com/gpu", value = "true", effect = "NO_SCHEDULE" } &&
      local.eks_edh_node_groups["edh-gpu"].metadata_options.http_put_response_hop_limit == 1 &&
      local.eks_edh_node_groups["edh-gpu"].min_size == 0 && local.eks_edh_node_groups["edh-gpu"].max_size == 2 &&
      local.eks_edh_node_groups["edh-gpu"].name == "cosmos3-edh-gpu"
    )
    error_message = "The EDH pool carries its pool label, the GPU labels, both taints and IMDS hop limit 1."
  }
  assert {
    condition = (
      keys(local.eks_edh_cluster_addons) == tolist(["eks-pod-identity-agent"]) &&
      local.eks_vpc_cni_configuration_values == jsonencode({ enableNetworkPolicy = "true" })
    )
    error_message = "EDH pools turn on the Pod Identity agent and NetworkPolicy enforcement."
  }
  assert {
    condition = alltrue([
      for name, value in { "tolerations[0].key" = "nvidia.com/gpu", "tolerations[1].key" = "pai.edh/dedicated", "tolerations[1].operator" = "Exists", "tolerations[1].effect" = "NoSchedule" } :
      contains([for s in helm_release.nvidia_device_plugin[0].set : "${s.name}=${s.value}"], "${name}=${value}")
    ])
    error_message = "The device plugin tolerates both the GPU taint and the EDH pool's taint."
  }
  assert {
    condition = (
      length(aws_autoscaling_group_tag.eks_edh_node_template) == 7 &&
      aws_autoscaling_group_tag.eks_edh_node_template["gpu/resources/nvidia.com/gpu"].tag[0].value == "1" &&
      aws_autoscaling_group_tag.eks_edh_node_template["gpu/resources/nvidia.com/gpu"].tag[0].key == "k8s.io/cluster-autoscaler/node-template/resources/nvidia.com/gpu" &&
      aws_autoscaling_group_tag.eks_edh_node_template["gpu/resources/ephemeral-storage"].tag[0].value == "180Gi" &&
      aws_autoscaling_group_tag.eks_edh_node_template["gpu/taint/pai.edh/dedicated"].tag[0].value == "true:NoSchedule" &&
      aws_autoscaling_group_tag.eks_edh_node_template["gpu/label/pai.edh/pool"].autoscaling_group_name == "eks-cosmos3-edh-gpu-example" &&
      alltrue([for t in aws_autoscaling_group_tag.eks_edh_node_template : t.tag[0].propagate_at_launch == false])
    )
    error_message = "The pool's Auto Scaling group gets the node-template tags with the instance type's real GPU count."
  }
  assert {
    condition = (
      aws_ssm_parameter.eks_scheduling[0].name == "/physical-ai/scheduling/eks/physical-ai-dev-cosmos3" &&
      jsondecode(aws_ssm_parameter.eks_scheduling[0].value).edh_pools.gpu.gpus_per_node == 1
    )
    error_message = "The cluster publishes what it offers the EDH front door."
  }
}

run "edh_pool_without_a_gpu_is_refused" {
  command = plan

  override_data {
    target = data.aws_ec2_instance_type.eks_edh["cpu"]
    values = { gpus = [] }
  }

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
    eks_edh_node_groups              = { cpu = { instance_types = ["m7i.4xlarge"], max_size = 1 } }
  }

  expect_failures = [data.aws_ec2_instance_type.eks_edh]
}

run "visibility_tag_waits_for_the_front_door" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.eks_edh_front_door
    values = { names = [], values = [] }
  }

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
    eks_edh_node_groups              = { gpu = { instance_types = ["g6e.4xlarge"], max_size = 2 } }
    edh_cluster_ids                  = ["edh-example"]
  }

  expect_failures = [data.aws_ssm_parameters_by_path.eks_edh_front_door]
}

run "visibility_tag_with_a_ready_front_door" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.eks_edh_front_door
    values = {
      names  = ["/physical-ai/edh/eks/physical-ai-dev-cosmos3"]
      values = [jsonencode({ schema = "pai-edh-eks/1", ready = true, edh_cluster_ids = ["edh-example"] })]
    }
  }

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
    eks_edh_node_groups              = { gpu = { instance_types = ["g6e.4xlarge"], max_size = 2 } }
    edh_cluster_ids                  = ["edh-example"]
  }

  assert {
    condition     = local.eks_edh_visibility_tags == { "edh:visibility:edh-example" = "true" }
    error_message = "With the front door ready for the same EDH cluster, the cluster gets EDH's visibility tag."
  }
}

run "visibility_tag_for_another_edh_cluster_is_refused" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.eks_edh_front_door
    values = {
      names  = ["/physical-ai/edh/eks/physical-ai-dev-cosmos3"]
      values = [jsonencode({ schema = "pai-edh-eks/1", ready = true, edh_cluster_ids = ["edh-example"] })]
    }
  }

  variables {
    enable_eks_cluster               = true
    eks_endpoint_public_access_cidrs = []
    edh_cluster_ids                  = ["edh-other"]
  }

  expect_failures = [data.aws_ssm_parameters_by_path.eks_edh_front_door]
}
