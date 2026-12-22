# Offline test of the scheduling parameter that job front doors read (edh-on-aws/infra discovers it). Mocked AWS
# provider, synthetic account 111122223333, no AWS calls:
#   terraform -chdir=isaac-lab-on-aws/infra init -backend=false && terraform -chdir=isaac-lab-on-aws/infra test

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_ec2_instance_type.batch
    values = { gpus = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }] }
  }
}

variables {
  aws_region = "us-east-1"
}

run "published_with_batch" {
  command = plan

  variables {
    enable_batch = true
  }

  override_resource {
    target = aws_batch_compute_environment.rl
    # The ARN is known only after apply; the test plans with it.
    override_during = plan
    values          = { arn = "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute" }
  }

  assert {
    condition     = aws_ssm_parameter.scheduling_batch[0].name == "/physical-ai/scheduling/batch/isaac-lab" && aws_ssm_parameter.scheduling_batch[0].type == "String"
    error_message = "The component publishes /<project>/scheduling/batch/isaac-lab as a plain String."
  }
  assert {
    condition = jsondecode(nonsensitive(aws_ssm_parameter.scheduling_batch[0].value)) == {
      schema                  = "pai-scheduling-batch/1"
      component               = "isaac-lab"
      compute_environment_arn = "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute"
      job_queue_priority      = 1
      instance_type           = "g6e.4xlarge"
      gpus_per_instance       = 1
      ecr_repositories        = ["physical-ai/isaac-lab"]
      workloads               = ["isaac-lab", "arena"]
    }
    error_message = "The document names the compute environment, the component queue's priority, the instance type, its GPU count and the repository the instance role pulls."
  }
}

run "nothing_without_batch" {
  command = plan

  assert {
    condition     = length(aws_ssm_parameter.scheduling_batch) == 0 && length(data.aws_ec2_instance_type.batch) == 0
    error_message = "Without enable_batch nothing is published or read."
  }
}

run "refuses_the_edh_tree" {
  command = plan

  variables {
    enable_batch = true
    project_name = "edh"
  }

  expect_failures = [aws_ssm_parameter.scheduling_batch]
}
