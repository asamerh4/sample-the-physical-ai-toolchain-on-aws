# Run with `terraform test` from edh-on-aws/eks. Both providers are mocked: no AWS credentials, no cluster. The runs
# prove what the root discovers and passes to the module, and that every missing input stops the plan with one
# message; the module's own tests cover the objects.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111122223333"
      arn        = "arn:aws:iam::111122223333:role/pai-admin"
      user_id    = "AROAEXAMPLEEXAMPLE"
    }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws", dns_suffix = "amazonaws.com", reverse_dns_prefix = "com.amazonaws" }
  }
  mock_data "aws_eks_cluster" {
    defaults = {
      arn                   = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version               = "1.37"
      endpoint              = "https://EXAMPLE.gr7.eu-west-1.eks.amazonaws.com"
      certificate_authority = [{ data = "ZHVtbXk=" }]
      access_config         = [{ authentication_mode = "API", bootstrap_cluster_creator_admin_permissions = false }]
      kubernetes_network_config = [{
        ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = []
      }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = []
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }
  mock_data "aws_vpc" {
    defaults = {
      cidr_block_associations = [{ association_id = "vpc-cidr-assoc-1aaaaaaaaaaaaaaaa", cidr_block = "10.40.0.0/16", state = "associated" }]
    }
  }
  mock_data "aws_ec2_instance_type" {
    defaults = {
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
      default_vcpus           = 16
      memory_size             = 131072
      supported_architectures = ["x86_64"]
    }
  }
  mock_data "aws_eks_addon" {
    defaults = { addon_version = "v1.3.0-eksbuild.1", configuration_values = "{\"enableNetworkPolicy\":\"true\"}" }
  }
  mock_data "aws_eks_node_groups" {
    defaults = { names = ["cosmos3-edh-gpu", "cosmos3-system"] }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/physical-ai/pai-dev-edh-eks-physical-ai-dev-cosmos3-job" }
  }
}

mock_provider "kubernetes" {}

# What edh-on-aws/infra and the Foundation publish (the job catalog's summary carries the run-records bucket).
override_data {
  target = data.aws_ssm_parameters_by_path.pai_edh
  values = {
    names = ["/physical-ai/edh/cluster-id", "/physical-ai/edh/controller-role-arn", "/physical-ai/edh/topology",
    "/physical-ai/edh/job-catalog"]
    values = ["edh-example", "arn:aws:iam::111122223333:role/edh-example-ControllerRole", "A",
    "{\"schema\":\"pai.edh/job-catalog-deployment-v1\",\"buckets\":{\"outputs\":\"physical-ai-dev-checkpoints-111122223333\",\"records\":\"physical-ai-dev-run-records-111122223333\"},\"records_uri\":\"s3://physical-ai-dev-run-records-111122223333/v1\"}"]
  }
}

override_data {
  target = data.aws_ssm_parameters_by_path.foundation
  values = {
    names  = ["/physical-ai/checkpoints-bucket", "/physical-ai/datasets-bucket", "/physical-ai/vpc-id"]
    values = ["physical-ai-dev-checkpoints-111122223333", "physical-ai-dev-datasets-111122223333", "vpc-1aaaaaaaaaaaaaaaa"]
  }
}

# The cluster's node groups: one labeled for EDH, one system group.
override_data {
  target = data.aws_eks_node_group.this["cosmos3-edh-gpu"]
  values = {
    labels         = { "pai.edh/pool" = "gpu", "nvidia.com/gpu.present" = "true" }
    instance_types = ["g6e.4xlarge"]
    scaling_config = [{ desired_size = 0, max_size = 2, min_size = 0 }]
  }
}

override_data {
  target = data.aws_eks_node_group.this["cosmos3-system"]
  values = {
    labels         = { "node.kubernetes.io/purpose" = "system" }
    instance_types = ["t3.medium"]
    scaling_config = [{ desired_size = 1, max_size = 2, min_size = 1 }]
  }
}

variables {
  aws_region   = "eu-west-1"
  cluster_name = "physical-ai-dev-cosmos3"
  profiles = {
    gpu-check = {
      image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
      gpus          = 1
      cpu           = 4
      memory_gib    = 16
      max_runtime_s = 1800
    }
  }
}

run "discovers_edh_the_buckets_and_the_pool" {
  command = plan

  assert {
    condition = (
      jsonencode(local.edh_cluster_ids) == jsonencode(["edh-example"]) &&
      jsonencode(local.controller_role_arns) == jsonencode(["arn:aws:iam::111122223333:role/edh-example-ControllerRole"]) &&
      jsonencode(local.gpu_pools) == jsonencode({ gpu = { instance_types = ["g6e.4xlarge"], max_nodes = 2 } }) &&
      local.outputs_bucket == "physical-ai-dev-checkpoints-111122223333" &&
      jsonencode(local.s3_read_prefixes) == jsonencode([{ bucket = "physical-ai-dev-datasets-111122223333", prefix = "" }]) &&
      length(module.front_door) == 1
    )
    error_message = "The root discovers the EDH cluster, its controller role, the buckets and the labeled EDH pool."
  }
}

run "explicit_inputs_win" {
  command = plan

  variables {
    edh_cluster_ids          = ["edh-example", "edh-team1"]
    edh_controller_role_arns = { "edh-team1" = "arn:aws:iam::111122223333:role/edh-team1-ControllerRole" }
    gpu_pools                = { gpu = { instance_types = ["g7.4xlarge"], max_nodes = 1 } }
    outputs_bucket           = "team-outputs-111122223333"
    s3_read_prefixes         = [{ bucket = "team-data-111122223333", prefix = "datasets/" }]
  }

  assert {
    condition = (
      jsonencode(local.controller_role_arns) == jsonencode(["arn:aws:iam::111122223333:role/edh-example-ControllerRole", "arn:aws:iam::111122223333:role/edh-team1-ControllerRole"]) &&
      jsonencode(local.gpu_pools) == jsonencode({ gpu = { instance_types = ["g7.4xlarge"], max_nodes = 1 } }) &&
      local.outputs_bucket == "team-outputs-111122223333" &&
      length(data.aws_eks_node_group.this) == 0
    )
    error_message = "Explicit EDH ids, roles, pools and buckets replace what is discovered (blue/green: two EDH clusters)."
  }
}

# The shape of the catalog_eks_profiles output of edh-on-aws/infra: the marker is a key of its own, the constants are
# the entry's declared ones, and the run contract names the records bucket.
run "catalog_profiles_are_mapped_to_the_module_format" {
  command = plan

  variables {
    profiles = {}
    catalog_profiles_json = jsonencode({
      gpu-check = {
        image          = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        tag_uri        = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab:3.0.0-run1", contract = "v1"
        gpus           = 1, cpu = 4, memory_gib = 16, shm_mib = 2048, scratch_gib = null, pool = "gpu"
        max_runtime_s  = 1800, default_runtime_s = 900, startup_s = 900, args = [], entrypoint = ["/opt/pai/check.sh"]
        allow_command  = false, constants = { LAUNCHER = "isaaclab.sh", AWS_REGION = "eu-west-1" }
        input_defaults = { DATASET_S3_URI = "s3://physical-ai-dev-datasets-111122223333/groot-data/" }
        marker         = "v1/1/0123456789ab"
        run_contract   = "{\"records\":\"s3://physical-ai-dev-run-records-111122223333/v1\",\"v\":1}"
      }
      cosmos-legacy = {
        image        = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/cosmos3@sha256:3333333333333333333333333333333333333333333333333333333333333333"
        contract     = "none", gpus = 1, cpu = 8, memory_gib = 60, max_runtime_s = 2700, entrypoint = ["python3", "-m", "gen"]
        marker       = "v1/2/abcdefabcdef"
        run_contract = null
      }
    })
  }

  assert {
    condition = (
      jsonencode(local.profiles["gpu-check"].constants) == jsonencode({
        LAUNCHER = "isaaclab.sh", PAI_CATALOG = "v1/1/0123456789ab", PAI_RUN_CONTRACT = "{\"records\":\"s3://physical-ai-dev-run-records-111122223333/v1\",\"v\":1}"
      }) &&
      jsonencode(local.profiles["gpu-check"].env_defaults) == jsonencode({ DATASET_S3_URI = "s3://physical-ai-dev-datasets-111122223333/groot-data/" }) &&
      length(local.profiles["gpu-check"].command) == 0 && local.profiles["gpu-check"].scratch_gib == 0 &&
      jsonencode(local.profiles["cosmos-legacy"].command) == jsonencode(["python3", "-m", "gen"]) &&
      jsonencode(local.profiles["cosmos-legacy"].constants) == jsonencode({ PAI_CATALOG = "v1/2/abcdefabcdef" }) &&
      local.profiles["cosmos-legacy"].shm_mib == 2048 && local.profiles["cosmos-legacy"].startup_s == 600
    )
    error_message = "Catalog profiles: the region comes from the policy, the marker becomes PAI_CATALOG and the run contract PAI_RUN_CONTRACT, input defaults stay overridable, and only a profile without the run contract runs its entrypoint as the command."
  }
  assert {
    condition     = jsonencode(local.records) == jsonencode({ bucket = "physical-ai-dev-run-records-111122223333", kms_key_arn = null }) && length(module.front_door) == 1
    error_message = "The job role gets the catalog's run-records bucket, discovered from /<project>/edh/job-catalog."
  }
}

run "catalog_profiles_without_a_records_bucket_stop_the_plan" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_edh
    values = {
      names  = ["/physical-ai/edh/cluster-id", "/physical-ai/edh/controller-role-arn"]
      values = ["edh-example", "arn:aws:iam::111122223333:role/edh-example-ControllerRole"]
    }
  }

  variables {
    profiles = {}
    catalog_profiles_json = jsonencode({
      gpu-check = {
        image        = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus         = 1, cpu = 4, memory_gib = 16, max_runtime_s = 1800, marker = "v1/1/0123456789ab"
        run_contract = "{\"records\":\"s3://physical-ai-dev-run-records-111122223333/v1\",\"v\":1}"
      }
    })
  }

  expect_failures = [terraform_data.inputs]
}

run "a_records_bucket_other_than_the_contracts_stops_the_plan" {
  command = plan

  variables {
    profiles       = {}
    records_bucket = "team-records-111122223333"
    catalog_profiles_json = jsonencode({
      gpu-check = {
        image        = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus         = 1, cpu = 4, memory_gib = 16, max_runtime_s = 1800, marker = "v1/1/0123456789ab"
        run_contract = "{\"records\":\"s3://physical-ai-dev-run-records-111122223333/v1\",\"v\":1}"
      }
    })
  }

  expect_failures = [terraform_data.inputs]
}

run "explicit_profile_overrides_the_catalog" {
  command = plan

  variables {
    catalog_profiles_json = jsonencode({
      gpu-check = {
        image = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus  = 1, cpu = 2, memory_gib = 8, max_runtime_s = 600
      }
    })
  }

  assert {
    condition     = local.profiles["gpu-check"].cpu == 4 && local.profiles["gpu-check"].memory_gib == 16
    error_message = "A profile in profiles replaces the catalog profile of the same id."
  }
}

run "missing_controller_role_stops_the_plan" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_edh
    values = { names = ["/physical-ai/edh/cluster-id"], values = ["edh-example"] }
  }

  expect_failures = [terraform_data.inputs]
}

run "missing_edh_cluster_id_stops_the_plan" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_edh
    values = { names = [], values = [] }
  }

  expect_failures = [terraform_data.inputs]
}

run "missing_outputs_bucket_stops_the_plan" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.foundation
    values = { names = [], values = [] }
  }

  expect_failures = [terraform_data.inputs]
}

run "cluster_without_an_edh_pool_stops_the_plan" {
  command = plan

  override_data {
    target = data.aws_eks_node_group.this["cosmos3-edh-gpu"]
    values = {
      labels         = { "node.kubernetes.io/purpose" = "gpu" }
      instance_types = ["p5.48xlarge"]
      scaling_config = [{ desired_size = 0, max_size = 1, min_size = 0 }]
    }
  }

  expect_failures = [terraform_data.inputs]
}

run "no_profile_stops_the_plan" {
  command = plan

  variables {
    profiles = {}
  }

  expect_failures = [terraform_data.inputs]
}
