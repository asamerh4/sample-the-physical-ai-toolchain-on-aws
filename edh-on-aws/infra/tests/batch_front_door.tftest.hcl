# Offline tests of the Batch front door in edh-on-aws/infra: discovery of the published components, one queue per
# component, the cancellation of unplaceable jobs and the stable submit policy. Mocked AWS provider, no AWS calls.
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
  # Published PAI Batch components: none unless a run overrides this.
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = { names = [], values = [] }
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
  # The front door without catalog entries; tests/catalog.tftest.hcl covers the definitions.
  catalog_lock_path = "tests/fixtures/job-catalog.lock.json"
  catalog_enabled   = []
}

run "front_door_off" {
  command = plan

  variables {
    enable_batch_front_door = false
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = (
      length(data.aws_ssm_parameters_by_path.pai_batch) == 0 && length(aws_batch_job_queue.batch_front_door) == 0 &&
      length(aws_iam_policy.batch_front_door_submit) == 0 && length(aws_cloudwatch_log_group.batch_front_door) == 0 &&
      length(aws_s3_bucket.run_records) == 0 && output.batch_front_door_submit_policy_json == null
    )
    error_message = "Off by default: nothing is read or created."
  }
}

run "nothing_published" {
  command = plan

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.batch_front_door_components]

  assert {
    condition     = length(aws_batch_job_queue.batch_front_door) == 0 && length(aws_iam_policy.batch_front_door_submit) == 1 && length(aws_cloudwatch_log_group.batch_front_door) == 1
    error_message = "Without a published component there is no queue; the stable submit policy exists already, so the one-time attachment can happen before the first component."
  }
}

run "discovers_published_components" {
  command = plan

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

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = toset(keys(aws_batch_job_queue.batch_front_door)) == toset(["gr00t", "isaac-lab"]) && aws_batch_job_queue.batch_front_door["isaac-lab"].name == "pai-dev-isaac-lab"
    error_message = "One front-door queue per published component, named <prefix><component>."
  }
  assert {
    condition = (
      aws_batch_job_queue.batch_front_door["isaac-lab"].priority == 1 &&
      aws_batch_job_queue.batch_front_door["isaac-lab"].compute_environment_order[0].compute_environment == "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute" &&
      length(aws_batch_job_queue.batch_front_door["isaac-lab"].compute_environment_order) == 1 &&
      aws_batch_job_queue.batch_front_door["isaac-lab"].scheduling_policy_arn == null
    )
    error_message = "The queue reuses exactly the component's compute environment, at the component queue's priority, without a scheduling policy."
  }
  assert {
    condition = toset([
      for a in aws_batch_job_queue.batch_front_door["gr00t"].job_state_time_limit_action : "${a.action}/${a.state}/${a.max_time_seconds}/${a.reason}"
      ]) == toset([
      "CANCEL/RUNNABLE/600/MISCONFIGURATION:COMPUTE_ENVIRONMENT_MAX_RESOURCE",
      "CANCEL/RUNNABLE/600/MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT",
    ])
    error_message = "Each queue cancels unplaceable jobs after 600 seconds, and never a job that waits for capacity."
  }
  assert {
    condition = (
      aws_batch_job_queue.batch_front_door["gr00t"].tags["edh:visibility:edh-test1"] == "true" &&
      aws_batch_job_queue.batch_front_door["gr00t"].tags["pai:protected"] == "true" &&
      !contains(keys(aws_batch_job_queue.batch_front_door["gr00t"].tags), "edh:ClusterId")
    )
    error_message = "Queues carry the visibility tag (exactly \"true\") and pai:protected, never EDH's own tags."
  }
  assert {
    condition     = output.batch_front_door.cli_settings.default_queue == null && output.batch_front_door.queues["gr00t"].source == "published"
    error_message = "With two components the CLI has no single default queue."
  }
}

run "published_priority" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":7,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = aws_batch_job_queue.batch_front_door["isaac-lab"].priority == 7 && output.batch_front_door.cli_settings.default_queue == "pai-dev-isaac-lab"
    error_message = "The front-door queue takes the component queue's published priority."
  }
}

run "priority_override" {
  command = plan

  variables {
    batch_front_door_queue_priority = 3
  }

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":7,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = aws_batch_job_queue.batch_front_door["isaac-lab"].priority == 3
    error_message = "batch_front_door_queue_priority overrides the published priority."
  }
}

run "ignores_invalid_published_parameters" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names = ["/physical-ai/scheduling/batch/isaac-lab", "/physical-ai/scheduling/batch/gr00t", "/physical-ai/scheduling/batch/other", "/physical-ai/scheduling/batch/broken"]
      values = [
        "{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"schema\":\"pai-scheduling-batch/2\"}",
        "{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-gr00t-compute\",\"component\":\"isaac-lab\",\"schema\":\"pai-scheduling-batch/1\"}",
        "{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/edh-test1-default-ce\",\"component\":\"other\",\"schema\":\"pai-scheduling-batch/1\"}",
        "not json",
      ]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.batch_front_door_published_parameters, check.batch_front_door_components]

  assert {
    condition     = length(aws_batch_job_queue.batch_front_door) == 0 && toset(local.bfd_published_invalid) == toset(["broken", "gr00t", "isaac-lab", "other"])
    error_message = "Parameters of another schema, for another component, on an EDH compute environment, or not JSON give no queue."
  }
}

run "component_filter" {
  command = plan

  variables {
    batch_front_door_components = ["gr00t", "cosmos"]
  }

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

  # cosmos publishes no Batch compute environment.
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.batch_front_door_component_filter]

  assert {
    condition     = keys(aws_batch_job_queue.batch_front_door) == ["gr00t"]
    error_message = "batch_front_door_components narrows the published components."
  }
}

run "explicit_queues" {
  command = plan

  variables {
    batch_front_door_queues = {
      # Overrides the published component of the same name: another compute environment, published values otherwise.
      isaac-lab = { compute_environment_arns = ["arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute-b"] }
      # A component that nobody publishes.
      extra = {
        compute_environment_arns = ["arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-extra"]
        instance_type            = "g6e.4xlarge"
        ecr_repositories         = ["physical-ai/isaac-lab"]
      }
    }
  }

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":5,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = (
      aws_batch_job_queue.batch_front_door["isaac-lab"].compute_environment_order[0].compute_environment == "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute-b" &&
      aws_batch_job_queue.batch_front_door["isaac-lab"].priority == 5 &&
      toset(local.bfd_components["isaac-lab"].ecr_repositories) == toset(["physical-ai/isaac-lab"]) && local.bfd_components["isaac-lab"].instance_type == "g6e.4xlarge" &&
      aws_batch_job_queue.batch_front_door["extra"].priority == 1 && output.batch_front_door.queues["extra"].source == "override"
    )
    error_message = "An explicit queue replaces the published compute environment and keeps the published values it does not set; a new one defaults to priority 1."
  }
}

run "refuses_a_compute_environment_of_another_account" {
  command = plan

  variables {
    batch_front_door_queues = {
      foreign = { compute_environment_arns = ["arn:aws:batch:us-east-1:123456789012:compute-environment/physical-ai-dev-rl-compute"] }
    }
  }

  expect_failures = [aws_batch_job_queue.batch_front_door, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "submit_policy_with_one_component" {
  command = plan

  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = {
      names  = ["/physical-ai/scheduling/batch/isaac-lab"]
      values = ["{\"compute_environment_arn\":\"arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute\",\"component\":\"isaac-lab\",\"ecr_repositories\":[\"physical-ai/isaac-lab\"],\"gpus_per_instance\":1,\"instance_type\":\"g6e.4xlarge\",\"job_queue_priority\":1,\"schema\":\"pai-scheduling-batch/1\",\"workloads\":[\"isaac-lab\"]}"]
    }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = jsondecode(output.batch_front_door_submit_policy_json).Statement[0].Resource == [
      "arn:aws:batch:us-east-1:111122223333:job-queue/pai-dev-*",
      "arn:aws:batch:us-east-1:111122223333:job-definition/pai-dev-*:*",
    ]
    error_message = "The submit policy names the queues and the job-definition revisions by the name prefix."
  }
  assert {
    condition = (
      jsondecode(output.batch_front_door_submit_policy_json).Statement[0].Condition.StringEquals == { "aws:ResourceTag/edh:visibility:edh-test1" = "true", "aws:ResourceTag/pai:protected" = "true" } &&
      jsondecode(output.batch_front_door_submit_policy_json).Statement[0].Action == "batch:SubmitJob" &&
      jsondecode(output.batch_front_door_submit_policy_json).Statement[1].Action == "batch:SubmitJob" &&
      jsondecode(output.batch_front_door_submit_policy_json).Statement[1].Resource == "arn:aws:batch:us-east-1:111122223333:job-definition/pai-dev-*" &&
      alltrue([for s in jsondecode(output.batch_front_door_submit_policy_json).Statement :
        !contains(flatten([s.Action]), "batch:TagResource") || try(s.Condition["ForAllValues:StringEquals"]["aws:TagKeys"], []) == ["edh:ClusterId", "edh:JobOwner"]
      ]) &&
      alltrue([for s in jsondecode(output.batch_front_door_submit_policy_json).Statement :
        alltrue([for r in flatten([s.Resource]) : strcontains(r, ":job/") || strcontains(r, ":job-queue/pai-dev-") || strcontains(r, ":job-definition/pai-dev-")])
      ]) &&
      !strcontains(output.batch_front_door_submit_policy_json, "iam:PassRole") && !strcontains(output.batch_front_door_submit_policy_json, "RegisterJobDefinition")
    )
    error_message = "Only tagged PAI resources, only EDH's two job tags; no role passing and no definition writes."
  }
}

# Adding a component and catalog entries must not change the document, so the one-time attachment stays valid.
run "submit_policy_is_stable" {
  command = plan

  variables {
    catalog_enabled = null
    catalog_images = {
      isaac-lab = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        contract = "v1"
      }
      gr00t-training-n17 = {
        uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/gr00t-training@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        contract = "v1"
      }
    }
  }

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

  # Two Arena entries have no locked image here; GR00T N1.7 has no archives and no dataset default.
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_entries_deployed, check.catalog_hints, check.catalog_input_defaults]

  assert {
    condition     = length(aws_batch_job_definition.catalog) == 4 && length(aws_batch_job_queue.batch_front_door) == 2
    error_message = "This run adds a component and four catalog entries."
  }
  assert {
    condition     = output.batch_front_door_submit_policy_json == run.submit_policy_with_one_component.batch_front_door_submit_policy_json
    error_message = "The submit policy must not change when components or catalog entries are added."
  }
  assert {
    condition     = output.batch_front_door.submit_policy_name == run.submit_policy_with_one_component.batch_front_door.submit_policy_name
    error_message = "The revisioned policy name, and so the one-time attachment, stays the same."
  }
}
