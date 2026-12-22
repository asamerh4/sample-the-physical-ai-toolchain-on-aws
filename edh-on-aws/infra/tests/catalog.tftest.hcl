# Offline tests of the training-job catalog in edh-on-aws/infra: mocked AWS provider, the fixture lock
# tests/fixtures/job-catalog.lock.json and a synthetic image lock; no AWS calls.
#   terraform -chdir=edh-on-aws/infra init -backend=false && terraform -chdir=edh-on-aws/infra test
# The EDH discovery mocks are those of bundle.tftest.hcl (account 111122223333, cluster edh-test1).

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_partition.current
    values = { partition = "aws" }
  }
  override_data {
    target = data.aws_caller_identity.batch_front_door
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_partition.batch_front_door
    values = { partition = "aws", dns_suffix = "amazonaws.com" }
  }
  override_data {
    target = data.aws_region.batch_front_door
    values = { region = "us-east-1" }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_root
    values = { names = ["/edh/edh-test1/cdk_completed"], values = ["true"] }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_configuration
    values = {
      names = [
        "/edh/edh-test1/configuration/AWSAccountId",
        "/edh/edh-test1/configuration/Region",
        "/edh/edh-test1/configuration/ClusterId",
        "/edh/edh-test1/configuration/Version",
        "/edh/edh-test1/configuration/VpcId",
        "/edh/edh-test1/configuration/PrivateSubnets",
        "/edh/edh-test1/configuration/PublicSubnets",
        "/edh/edh-test1/configuration/ControllerIAMRole",
        "/edh/edh-test1/configuration/ControllerIAMRoleArn",
        "/edh/edh-test1/configuration/VdiNodeIAMRole",
        "/edh/edh-test1/configuration/VdiNodeSecurityGroup",
        "/edh/edh-test1/configuration/LoadBalancerDNSName",
        "/edh/edh-test1/configuration/LoadBalancerArn",
        "/edh/edh-test1/configuration/CustomAMIMap",
        "/edh/edh-test1/configuration/NestedVirtLauncherLambda",
      ]
      values = [
        "111122223333",
        "us-east-1",
        "edh-test1",
        "26.11.0",
        "vpc-0e0e001",
        "['subnet-0a00001', 'subnet-0b00001', 'subnet-0c00001']",
        "['subnet-0d00001', 'subnet-0d00002', 'subnet-0d00003']",
        "edh-test1-ControllerRole-TEST",
        "arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST",
        "edh-test1-VdiNodeRole-TEST",
        "sg-0aaa001",
        "edh-test1-viewer-1.us-east-1.elb.amazonaws.com",
        "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/edh-test1-viewer/0",
        "{'x86_64': {'ubuntu2404': 'ami-0123abc', 'amazonlinux2023': ''}}",
        "arn:aws:lambda:us-east-1:111122223333:function:edh-test1-NestedVirtLauncher",
      ]
    }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_dcv
    values = { names = ["/edh/edh-test1/dcv/high_scale_enabled"], values = ["true"] }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_foundation
    values = {
      names  = ["/physical-ai/checkpoints-bucket", "/physical-ai/datasets-bucket", "/physical-ai/models-bucket"]
      values = ["physical-ai-dev-checkpoints-111122223333", "physical-ai-dev-datasets-111122223333", "physical-ai-dev-models-111122223333"]
    }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_edh
    values = { names = [], values = [] }
  }
  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block              = "10.20.0.0/16"
      cidr_block_associations = [{ association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" }]
      tags                    = { Name = "edh-test1-VPC" }
    }
  }
  override_data {
    target = data.aws_availability_zones.available
    values = {
      names    = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d"]
      zone_ids = ["use1-az1", "use1-az2", "use1-az4", "use1-az6"]
    }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0a00001"]
    values = { id = "subnet-0a00001", availability_zone = "us-east-1a" }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0b00001"]
    values = { id = "subnet-0b00001", availability_zone = "us-east-1b" }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0c00001"]
    values = { id = "subnet-0c00001", availability_zone = "us-east-1c" }
  }
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0a00001"]
    values = { ids = ["rtb-0a00001"] }
  }
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0b00001"]
    values = { ids = ["rtb-0b00001"] }
  }
  # The third EDH private subnet has no explicit association: it uses the VPC's main route table.
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0c00001"]
    values = { ids = [] }
  }
  override_data {
    target = data.aws_route_tables.edh_main
    values = { ids = ["rtb-0e00009"] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0a00001"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0b00001"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0e00009"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_lb_listener.edh_https
    values = { certificate_arn = "arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000" }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_lists.edh_vpc_trust
    values = { ids = ["pl-0a00001"] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_vpc_trust["pl-0a00001"]
    values = { id = "pl-0a00001", name = "edh-test1-VPC-IP_V4", entries = [{ cidr = "10.20.0.0/16", description = "VPC" }] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_lists.edh_clients
    values = { ids = ["pl-0b00001"] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_clients
    values = { id = "pl-0b00001", name = "edh-test1-Clients-IP_V4", max_entries = 16, entries = [{ cidr = "198.51.100.0/24", description = "office" }] }
  }
  override_data {
    target = data.aws_iam_role_policy_attachments.edh_controller
    values = { attached_policies = [] }
  }
  override_data {
    target = data.aws_iam_roles.edh_capacity
    values = { names = ["edh-test1-DcvPlacementRole"], arns = ["arn:aws:iam::111122223333:role/edh-test1-DcvPlacementRole"] }
  }
  # Tags of the reservations listed in existing_capacity_reservation_ids: none yet (an untagged reservation).
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = { resource_tag_mapping_list = [] }
  }
  # The two components that isaac-lab-on-aws and isaac-gr00t-on-aws publish when they create their compute
  # environments (runs override this to change what is deployed).
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names = ["/physical-ai/scheduling/batch/gr00t", "/physical-ai/scheduling/batch/isaac-lab"]
      values = [
        "{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-gr00t-compute\",\"component\":\"gr00t\",\"ecr_repositories\":[\"physical-ai/gr00t-training\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"gr00t\"]}",
        "{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\",\"arena\"]}",
      ]
    }
  }
  # EC2's description of the instance types that the fit checks read (synthetic values).
  override_data {
    target = data.aws_ec2_instance_type.catalog["g6e.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 131072
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["g6.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 65536
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 22888, name = "L4" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["p4d.24xlarge"]
    values = {
      default_vcpus           = 96
      memory_size             = 1179648
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 8, manufacturer = "NVIDIA", memory_size = 40960, name = "A100" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["g5g.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 32768
      supported_architectures = ["arm64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 15360, name = "T4g" }]
    }
  }
}

variables {
  aws_region                    = "us-east-1"
  edh_cluster_id                = "edh-test1"
  pai_secondary_cidr            = "10.30.0.0/16"
  acknowledge_edh_vpc_lifecycle = true
  desktop_budget_limit_usd      = 500
  budget_alert_emails           = ["team@example.com"]
  write_bundle_files            = false

  enable_batch_front_door = true
  catalog_lock_path       = "tests/fixtures/job-catalog.lock.json"
  # The image lock that `pai edh admin catalog images --write-lock` writes (synthetic digests).
  catalog_images = {
    isaac-lab = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      tag      = "3.0.0-beta2-g1-pairun1-0a0a0a0a-0b0b0b0b"
      contract = "v1"
    }
    gr00t-training-n17 = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/gr00t-training@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      contract = "v1"
    }
    arena-g1-velocity = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
      contract = "v1"
    }
    arena-base = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
      contract = "none"
    }
  }
}

run "deploys_the_default_entries" {
  command = plan

  # GR00T N1.7 without staged archives and without a dataset default: both are hints, not failures.
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]

  assert {
    condition     = length(local.catalog_digest_mismatch) == 0
    error_message = "Terraform's jsonencode must reproduce the compiler's digest of every entry in the lock."
  }
  assert {
    condition     = toset(keys(aws_batch_job_definition.catalog)) == toset(["arena-g1-velocity-eval", "arena-smoke", "gpu-check", "gpu-check-gr00t", "gr00t-n17-finetune", "isaac-lab-ppo"])
    error_message = "Every entry that is enabled by default and has a locked image, a component and a fit is deployed."
  }
  assert {
    condition     = aws_batch_job_definition.catalog["isaac-lab-ppo"].name == "pai-dev-isaac-lab-ppo" && !aws_batch_job_definition.catalog["isaac-lab-ppo"].propagate_tags && aws_batch_job_definition.catalog["isaac-lab-ppo"].deregister_on_new_revision
    error_message = "Definitions are <prefix><entry id>, do not propagate their tags and keep one revision."
  }
  assert {
    condition = alltrue([
      for d in values(aws_batch_job_definition.catalog) :
      length(d.tags) == 8 && d.tags["edh:visibility:edh-test1"] == "true" && d.tags["pai:protected"] == "true" && !contains(keys(d.tags), "edh:ClusterId") && !contains(keys(d.tags), "edh:JobOwner")
    ])
    error_message = "Each definition carries 8 tags, the visibility value exactly \"true\", and never EDH's own tags."
  }
  assert {
    condition = (
      aws_batch_job_definition.catalog["isaac-lab-ppo"].tags["pai:queue"] == "pai-dev-isaac-lab" &&
      aws_batch_job_definition.catalog["gr00t-n17-finetune"].tags["pai:queue"] == "pai-dev-gr00t" &&
      aws_batch_job_definition.catalog["isaac-lab-ppo"].tags["pai:instance-type"] == "g6e.4xlarge" &&
      aws_batch_job_definition.catalog["arena-smoke"].tags["pai:workload"] == "arena-smoke"
    )
    error_message = "pai:queue names the component's front-door queue; pai:instance-type comes from the component."
  }
  assert {
    condition     = jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).image == "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" && jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).command == ["batch-train"]
    error_message = "The image is the locked digest and the command the entry's cmd."
  }
  assert {
    condition     = jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).jobRoleArn == "arn:aws:iam::111122223333:role/physical-ai/pai-dev-job-isaac-lab-ppo"
    error_message = "Each definition runs under its entry's own job role."
  }
  assert {
    condition     = jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).resourceRequirements == [{ type = "GPU", value = "1" }, { type = "VCPU", value = "16" }, { type = "MEMORY", value = "60000" }]
    error_message = "The definition requests the entry's GPUs, vCPUs and memory."
  }
  assert {
    condition = { for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.name => e.value if !startswith(e.name, "PAI_RUN_CONTRACT") } == {
      TASK               = "Isaac-Velocity-Flat-G1-v0"
      NUM_ENVS           = "256"
      MAX_ITERATIONS     = "10"
      FRAMEWORK          = "rsl_rl"
      PROC_PER_NODE      = "1"
      ACCEPT_EULA        = "Y"
      PRIVACY_CONSENT    = "Y"
      AWS_REGION         = "us-east-1"
      AWS_DEFAULT_REGION = "us-east-1"
      PAI_EDH_PROFILE    = "isaac-lab-ppo"
      PAI_BACKEND        = "batch"
      PAI_CATALOG        = local.catalog_entries["isaac-lab-ppo"].marker
    }
    error_message = "The environment is the portal preset's settings, the resolved constants and the markers, and never a runtime constant (PAI_EDH_TIMEOUT_SECONDS)."
  }
  assert {
    condition = (
      jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).records == "s3://physical-ai-dev-run-records-111122223333/v1" &&
      jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).outputs.bucket == "physical-ai-dev-checkpoints-111122223333" &&
      jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).outputs.base == "edh-runs/isaac-lab-ppo" &&
      jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).max_runtime_s == 28800 &&
      jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).default_runtime_s == 1800
    )
    error_message = "PAI_RUN_CONTRACT is valid JSON with the records URI, the outputs bucket, the entry's cap and the portal preset's runtime."
  }
  assert {
    condition = (
      jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).linuxParameters == { initProcessEnabled = true, sharedMemorySize = 16384 } &&
      jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).logConfiguration.options["awslogs-group"] == "/aws/batch/pai-dev-front-door" &&
      jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).logConfiguration.options["awslogs-stream-prefix"] == "isaac-lab-ppo"
    )
    error_message = "Shared memory, the init process and the front-door log group with the entry as stream prefix."
  }
  assert {
    condition = (
      aws_batch_job_definition.catalog["isaac-lab-ppo"].retry_strategy[0].attempts == 2 &&
      aws_batch_job_definition.catalog["isaac-lab-ppo"].retry_strategy[0].evaluate_on_exit[0].on_status_reason == "Host EC2*" &&
      aws_batch_job_definition.catalog["isaac-lab-ppo"].retry_strategy[0].evaluate_on_exit[0].action == "RETRY" &&
      aws_batch_job_definition.catalog["isaac-lab-ppo"].retry_strategy[0].evaluate_on_exit[1].on_reason == "*" &&
      aws_batch_job_definition.catalog["isaac-lab-ppo"].timeout[0].attempt_duration_seconds == 1800
    )
    error_message = "Retries on host failures only; the timeout is the portal preset's runtime."
  }
  assert {
    condition = (
      jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).ulimits == [{ name = "memlock", softLimit = -1, hardLimit = -1 }, { name = "stack", softLimit = 67108864, hardLimit = 67108864 }] &&
      length([for e in jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).environment : e if contains(["GROOT_BASE_MODEL_ARCHIVE_S3_URI", "GROOT_BASE_MODEL_SHA256", "COSMOS_REASON2_ARCHIVE_S3_URI", "COSMOS_REASON2_SHA256", "DATASET_S3_URI", "HF_TOKEN_SECRET_ID"], e.name)]) == 0
    )
    error_message = "An optional constant group that is not set, an unset input default and an unconfigured optional secret render nothing."
  }
  assert {
    condition = (
      !contains([for e in jsondecode(aws_batch_job_definition.catalog["arena-smoke"].container_properties).environment : e.name], "PAI_RUN_CONTRACT") &&
      { for e in jsondecode(aws_batch_job_definition.catalog["arena-smoke"].container_properties).environment : e.name => e.value }["OMNI_KIT_ACCEPT_EULA"] == "YES" &&
      aws_batch_job_definition.catalog["arena-smoke"].retry_strategy[0].attempts == 2
    )
    error_message = "An entry without the run contract (legacy mode) gets no PAI_RUN_CONTRACT and keeps its imported constants."
  }
  assert {
    condition     = jsondecode(one([for e in jsondecode(aws_batch_job_definition.catalog["gpu-check-gr00t"].container_properties).environment : e.value if e.name == "PAI_RUN_CONTRACT"])).entrypoint == ["/bin/bash", "-c"] && length(jsondecode(aws_batch_job_definition.catalog["gpu-check-gr00t"].container_properties).command) == 1
    error_message = "An entrypoint override travels in the run contract; the command stays the entry's cmd."
  }
  assert {
    condition = (
      toset(keys(aws_iam_role.catalog_job)) == toset(keys(aws_batch_job_definition.catalog)) &&
      aws_iam_role.catalog_job["isaac-lab-ppo"].name == "pai-dev-job-isaac-lab-ppo" && aws_iam_role.catalog_job["isaac-lab-ppo"].path == "/physical-ai/" &&
      jsondecode(aws_iam_role.catalog_job["isaac-lab-ppo"].assume_role_policy).Statement[0].Principal.Service == "ecs-tasks.amazonaws.com" &&
      jsondecode(aws_iam_role.catalog_job["isaac-lab-ppo"].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111122223333"
    )
    error_message = "One job role per deployed entry, assumable by ECS tasks of this account only."
  }
  assert {
    condition = (
      contains(one([for s in jsondecode(aws_iam_role_policy.catalog_job["arena-g1-velocity-eval"].policy).Statement : s.Resource if s.Sid == "ReadInputs"]), "arn:aws:s3:::physical-ai-dev-checkpoints-111122223333/edh-runs/isaac-lab-ppo/*") &&
      !strcontains(aws_iam_role_policy.catalog_job["arena-g1-velocity-eval"].policy, "physical-ai-dev-models-111122223333")
    )
    error_message = "The Arena evaluation reads its producer's outputs in the outputs bucket, and no kept copies (it must read from the bucket it writes)."
  }
  assert {
    condition     = contains(one([for s in jsondecode(aws_iam_role_policy.catalog_job["gr00t-n17-finetune"].policy).Statement : s.Resource if s.Sid == "ReadInputs"]), "arn:aws:s3:::physical-ai-dev-datasets-111122223333/groot-data/*")
    error_message = "The dataset input reads the datasets scope."
  }
  assert {
    condition     = toset(keys(aws_ssm_parameter.job_catalog_entry)) == toset(["arena-g1-velocity-eval", "arena-smoke", "gpu-check", "gpu-check-gr00t", "gr00t-n17-finetune", "isaac-lab-ppo"]) && aws_ssm_parameter.job_catalog[0].name == "/physical-ai/edh/job-catalog" && aws_ssm_parameter.job_catalog[0].tier == "Intelligent-Tiering"
    error_message = "The summary and one parameter per enabled entry are published under /<project>/edh/job-catalog."
  }
  assert {
    condition     = jsondecode(nonsensitive(aws_ssm_parameter.job_catalog[0].value)).entries["gr00t-n16-finetune"] == { state = "off", batch = "off" } && jsondecode(nonsensitive(aws_ssm_parameter.job_catalog[0].value)).entries["isaac-lab-ppo"] == { state = "ok", batch = "deployed" }
    error_message = "The summary lists every entry with its state."
  }
}

run "eks_profile_values" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\",\"arena\"]}"]
    }
  }

  # Without the GR00T component its entries have no queue (no-component).
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition = (
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].pool == "gpu" && jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].cpu == 14 &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].memory_gib == 100 &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].tag_uri == "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab:3.0.0-beta2-g1-pairun1-0a0a0a0a-0b0b0b0b" &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].default_runtime_s == 1800 &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].args == ["batch-train"] &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].env_defaults == { TASK = "Isaac-Velocity-Flat-G1-v0", NUM_ENVS = "256", MAX_ITERATIONS = "10", FRAMEWORK = "rsl_rl" } &&
      jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].outputs_env == { CHECKPOINT_BUCKET = "{outputs.bucket}", CHECKPOINT_PREFIX = "{outputs.prefix}" } &&
      contains(jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].allowed_env, "MAX_ITERATIONS") &&
      contains(jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].allowed_env, "PAI_RUN_ID") &&
      contains(jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].allowed_env, "PAI_RUN_META") &&
      jsondecode(jsondecode(output.catalog_eks_profiles)["isaac-lab-ppo"].run_contract).records == "s3://physical-ai-dev-run-records-111122223333/v1"
    )
    error_message = "The EKS profile values of an entry come from its EKS backend, the image lock and the derived runtimes."
  }
  assert {
    condition     = !contains(keys(jsondecode(output.catalog_eks_profiles)), "gpu-check-gr00t") && !contains(keys(jsondecode(output.catalog_eks_profiles)), "gr00t-n16-finetune")
    error_message = "Entries without an EKS backend, and entries that are off, have no EKS profile values."
  }
  assert {
    condition     = local.catalog_batch_state["gpu-check-gr00t"] == "no-component" && local.catalog_batch_state["gr00t-n17-finetune"] == "no-component"
    error_message = "Entries of a component that is not deployed are skipped with no-component."
  }
  assert {
    condition     = output.catalog_cli_settings.batch.defaultQueue == "pai-dev-isaac-lab" && output.catalog_cli_settings.runs.recordsBucket == "physical-ai-dev-run-records-111122223333"
    error_message = "With one component, its queue is the CLI's default queue."
  }
}

run "skip_reasons" {
  command = plan

  variables {
    catalog_enabled = ["arena-g1-dex3-eval", "arena-g1-velocity-eval", "cosmos3-nano-generate", "gpu-check", "gpu-check-gr00t", "gr00t-n16-finetune", "gr00t-n17-finetune", "gr00t-n17-finetune-4gpu", "isaac-lab-ppo"]
    catalog_images = {
      isaac-lab = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        contract = "v1"
      }
      gr00t-training-n17 = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/gr00t-training@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        contract = "v1"
      }
      # Built without the run-contract layer: an entry that needs the contract is not deployed.
      arena-g1-velocity = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
        contract = "none"
      }
      # Without the feature label the entry requires.
      arena-g1-dex3 = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        contract = "v1"
      }
      cosmos3-job = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/cosmos3-job@sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        contract = "v1"
      }
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition = local.catalog_batch_state == {
      "arena-g1-dex3-eval"      = "needs-change"
      "arena-g1-velocity-eval"  = "needs-contract"
      "arena-smoke"             = "off"
      "cosmos3-nano-generate"   = "needs-adoption-value"
      "gpu-check"               = "deployed"
      "gpu-check-gr00t"         = "deployed"
      "gr00t-n16-finetune"      = "needs-image"
      "gr00t-n17-finetune"      = "deployed"
      "gr00t-n17-finetune-4gpu" = "does-not-fit"
      "isaac-lab-ppo"           = "deployed"
    }
    error_message = "Each enabled entry is deployed or skipped with its reason; nothing fails the plan."
  }
  assert {
    condition = (
      strcontains(local.catalog_detail["cosmos3-nano-generate"], "catalog_adoption_values[\"cosmos3_nano_archive\"]") &&
      strcontains(local.catalog_detail["gr00t-n17-finetune-4gpu"], "4 GPUs, g6e.4xlarge has 1") &&
      strcontains(local.catalog_detail["arena-g1-dex3-eval"], "arena-dex3-io=v2") &&
      strcontains(local.catalog_detail["gr00t-n16-finetune"], "pai edh admin catalog images")
    )
    error_message = "Each skip names what to set or do."
  }
  assert {
    condition     = toset(keys(aws_batch_job_definition.catalog)) == toset(["gpu-check", "gpu-check-gr00t", "gr00t-n17-finetune", "isaac-lab-ppo"])
    error_message = "Only deployable entries get a definition."
  }
  assert {
    condition     = jsondecode(nonsensitive(aws_ssm_parameter.job_catalog_entry["cosmos3-nano-generate"].value)).state == "needs-adoption-value" && jsondecode(nonsensitive(aws_ssm_parameter.job_catalog_entry["cosmos3-nano-generate"].value)).batch == null
    error_message = "An EKS-only entry is published with its state and no Batch part."
  }
}

run "adoption_values_and_secrets" {
  command = plan

  variables {
    catalog_adoption_values = {
      gr00t_n17_dataset            = "s3://physical-ai-dev-datasets-111122223333/groot-data/pick_place_data/"
      gr00t_n17_base_model_archive = "s3://physical-ai-dev-models-111122223333/archives/gr00t-n17-3b.tar"
      gr00t_n17_base_model_sha256  = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      cosmos_reason2_archive       = "s3://physical-ai-dev-models-111122223333/archives/cosmos-reason2-2b.tar"
      cosmos_reason2_sha256        = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
    }
    catalog_secrets = { hf-token = "arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf" }
  }

  # Archives staged and the dataset default set: no hint remains.
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = (
      { for e in jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).environment : e.name => e.value }["GROOT_BASE_MODEL_ARCHIVE_S3_URI"] == "s3://physical-ai-dev-models-111122223333/archives/gr00t-n17-3b.tar" &&
      { for e in jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).environment : e.name => e.value }["COSMOS_REASON2_SHA256"] == "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210" &&
      { for e in jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).environment : e.name => e.value }["DATASET_S3_URI"] == "s3://physical-ai-dev-datasets-111122223333/groot-data/pick_place_data/" &&
      { for e in jsondecode(aws_batch_job_definition.catalog["gr00t-n17-finetune"].container_properties).environment : e.name => e.value }["HF_TOKEN_SECRET_ID"] == "arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf"
    )
    error_message = "Adoption values fill the constants and the input default; a configured secret reaches the job only as its ARN."
  }
  assert {
    condition = (
      contains(one([for s in jsondecode(aws_iam_role_policy.catalog_job["gr00t-n17-finetune"].policy).Statement : s.Resource if s.Sid == "ReadInputs"]), "arn:aws:s3:::physical-ai-dev-models-111122223333/archives/gr00t-n17-3b.tar") &&
      one([for s in jsondecode(aws_iam_role_policy.catalog_job["gr00t-n17-finetune"].policy).Statement : s.Resource if s.Sid == "ReadConfiguredSecrets"]) == ["arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf"] &&
      !strcontains(aws_iam_role_policy.catalog_job["isaac-lab-ppo"].policy, "secretsmanager")
    )
    error_message = "The role reads exactly the staged archives, and only an entry with a configured secret may read it."
  }
}

run "refuses_a_partial_constant_group" {
  command = plan

  variables {
    catalog_adoption_values = { gr00t_n17_base_model_archive = "s3://physical-ai-dev-models-111122223333/archives/gr00t-n17-3b.tar" }
  }

  # A partial group is not a hint that is met, and the dataset default is not set either.
  expect_failures = [terraform_data.catalog_lock, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]
}

run "refuses_an_archive_that_is_not_one_object" {
  command = plan

  variables {
    catalog_adoption_values = {
      gr00t_n17_base_model_archive = "s3://physical-ai-dev-models-111122223333/archives/"
      gr00t_n17_base_model_sha256  = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      cosmos_reason2_archive       = "s3://physical-ai-dev-models-111122223333/archives/*.tar"
      cosmos_reason2_sha256        = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
    }
  }

  # The dataset default is still not set.
  expect_failures = [terraform_data.catalog_lock, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_input_defaults]
}

run "refuses_a_lock_edited_by_hand" {
  command = plan

  variables {
    catalog_lock_path = "tests/fixtures/job-catalog.tampered.lock.json"
    catalog_enabled   = ["gpu-check"]
  }

  expect_failures = [terraform_data.catalog_lock, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_a_missing_lock_path" {
  command = plan

  variables {
    catalog_lock_path = "tests/fixtures/missing.lock.json"
  }

  expect_failures = [terraform_data.catalog_lock, check.catalog_lock_present, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_an_unknown_entry" {
  command = plan

  variables {
    catalog_enabled = ["gpu-check", "no-such-entry"]
  }

  expect_failures = [terraform_data.catalog_lock, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_an_image_the_compute_environment_cannot_pull" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab-arena\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  # Without the GR00T component its entries have no queue.
  expect_failures = [aws_batch_job_definition.catalog, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]
}

run "fit_checks_gpu_memory_and_instance_memory" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition = (
      local.catalog_batch_state["gpu-check"] == "deployed" && local.catalog_batch_state["isaac-lab-ppo"] == "does-not-fit" &&
      local.catalog_batch_state["arena-smoke"] == "does-not-fit" &&
      strcontains(local.catalog_detail["isaac-lab-ppo"], "40 GiB per GPU, g6.4xlarge has 22888 MiB") &&
      strcontains(local.catalog_detail["arena-smoke"], "122880 MiB of memory, g6.4xlarge offers 61603")
    )
    error_message = "Entries that need more GPU memory or instance memory than the component offers are not deployed there."
  }
}

run "fit_checks_rt_cores" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":8,\"instance_type\":\"p4d.24xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition = (
      local.catalog_batch_state["gpu-check"] == "deployed" && local.catalog_batch_state["isaac-lab-ppo"] == "does-not-fit" &&
      strcontains(local.catalog_detail["isaac-lab-ppo"], "a GPU with RT cores, p4d.24xlarge has NVIDIA A100")
    )
    error_message = "Isaac Sim rendering needs RT cores, judged by the GPU name: an A100 instance gets no rendering entry."
  }
}

run "fit_checks_architecture" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g5g.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition     = local.catalog_batch_state["gpu-check"] == "does-not-fit" && strcontains(local.catalog_detail["gpu-check"], "x86_64 (catalog images are linux/amd64), g5g.4xlarge is not")
    error_message = "Every catalog image is linux/amd64: an Arm instance runs none of them."
  }
}

run "skip_fit_checks" {
  command = plan

  variables {
    catalog_skip_fit_checks = true
  }

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition     = local.catalog_batch_state["isaac-lab-ppo"] == "deployed" && length(data.aws_ec2_instance_type.catalog) == 0
    error_message = "catalog_skip_fit_checks deploys without reading or checking the instance type."
  }
}

run "legacy_mode_without_the_run_contract" {
  command = plan

  variables {
    catalog_images = {
      isaac-lab = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        contract = "none"
      }
      gr00t-training-n17 = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/gr00t-training@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        contract = "none"
      }
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults, check.catalog_entries_deployed]

  assert {
    condition = (
      local.catalog_batch_state["isaac-lab-ppo"] == "deployed" &&
      !contains([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.name], "PAI_RUN_CONTRACT") &&
      !contains([for e in jsondecode(aws_batch_job_definition.catalog["isaac-lab-ppo"].container_properties).environment : e.name], "CHECKPOINT_PREFIX") &&
      local.catalog_batch_state["gpu-check-gr00t"] == "needs-contract"
    )
    error_message = "Without the run contract an entry runs in legacy mode (no contract, no output variables in the definition), and an entry that needs the contract is not deployed."
  }
}

# Canonical JSON parity for the committed catalog: once edh-on-aws/catalog/catalog.lock.json is compiled, Terraform
# must reproduce the compiler's digest of every entry and find its derived values (the fixture lock otherwise).
run "builtin_lock_parity" {
  command = plan

  variables {
    catalog_lock_path = fileexists("../catalog/catalog.lock.json") ? "../catalog/catalog.lock.json" : "tests/fixtures/job-catalog.lock.json"
    catalog_enabled   = []
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = local.catalog_lock_schema_ok && local.catalog_version_ok && length(local.catalog_ids) > 0
    error_message = "The catalog lock must be a pai.edh/job-catalog-lock-v1 document that this checkout can read."
  }
  assert {
    condition     = length(local.catalog_digest_mismatch) == 0
    error_message = "Terraform's jsonencode must reproduce the compiler's digest of every entry: ${join(", ", local.catalog_digest_mismatch)}."
  }
  assert {
    condition     = length(local.catalog_underived) == 0
    error_message = "Every entry must carry the compiler's derived values: ${join(", ", local.catalog_underived)}."
  }
}

# ------------------------------------------------------------------------- Cosmos 3 Nano weights build (opt-in)

run "cosmos3_weights_build_is_off_by_default" {
  command         = plan
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]

  assert {
    condition     = length(aws_codebuild_project.cosmos3_weights) == 0 && length(aws_iam_role.cosmos3_weights) == 0 && output.cosmos3_weights_start_command == null
    error_message = "The weights build exists only with cosmos3_weights_build = true."
  }
}

run "cosmos3_weights_build_reads_one_secret_and_writes_one_prefix" {
  command         = plan
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_input_defaults]

  variables {
    cosmos3_weights_build = true
    catalog_secrets       = { hf-token = "arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf" }
  }

  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.cosmos3_weights[0].policy).Statement) == 3 &&
      one([for s in jsondecode(aws_iam_role_policy.cosmos3_weights[0].policy).Statement : s.Resource if s.Sid == "ReadTheHuggingFaceToken"]) == "arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf" &&
      one([for s in jsondecode(aws_iam_role_policy.cosmos3_weights[0].policy).Statement : s.Resource if s.Sid == "WriteTheBundle"]) == "arn:aws:s3:::physical-ai-dev-datasets-111122223333/cosmos3-assets/archives/*" &&
      !strcontains(aws_iam_role_policy.cosmos3_weights[0].policy, "Delete") &&
      !strcontains(aws_iam_role_policy.cosmos3_weights[0].policy, "s3:ListBucket") &&
      !strcontains(aws_iam_role_policy.cosmos3_weights[0].policy, "\"*\"")
    )
    error_message = "The build role reads exactly the token secret and writes only objects under cosmos3-assets/archives/ (no delete, no listing, no wildcard resource)."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role.cosmos3_weights[0].assume_role_policy).Statement[0].Principal.Service == "codebuild.amazonaws.com" &&
      jsondecode(aws_iam_role.cosmos3_weights[0].assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:codebuild:us-east-1:111122223333:project/physical-ai-dev-cosmos3-weights" &&
      aws_iam_role.cosmos3_weights[0].tags["pai:protected"] == "true"
    )
    error_message = "Only this CodeBuild project may assume the role, and the role carries the guardrail tag."
  }
  assert {
    condition = (
      aws_codebuild_project.cosmos3_weights[0].source[0].type == "NO_SOURCE" &&
      strcontains(aws_codebuild_project.cosmos3_weights[0].source[0].buildspec, "--require-hashes") &&
      { for v in aws_codebuild_project.cosmos3_weights[0].environment[0].environment_variable : v.name => v.value }["COSMOS3_STAGE_S3_PREFIX"] == "s3://physical-ai-dev-datasets-111122223333/cosmos3-assets/archives" &&
      aws_codebuild_project.cosmos3_weights[0].environment[0].privileged_mode != true
    )
    error_message = "The build carries its files in the buildspec, installs only hashed packages, writes to the archive prefix and is not privileged."
  }
}

run "cosmos3_weights_build_needs_the_token" {
  command         = plan
  expect_failures = [aws_iam_role.cosmos3_weights, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]

  variables {
    cosmos3_weights_build = true
  }
}
