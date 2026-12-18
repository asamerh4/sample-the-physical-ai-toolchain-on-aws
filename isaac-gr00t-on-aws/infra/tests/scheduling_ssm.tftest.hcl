# Offline test of the scheduling parameter that job front doors read (edh-on-aws/infra discovers it). Mocked AWS
# provider, synthetic account 111122223333, no AWS calls:
#   terraform -chdir=isaac-gr00t-on-aws/infra init -backend=false && terraform -chdir=isaac-gr00t-on-aws/infra test

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_ec2_instance_type.batch
    values = { gpus = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }] }
  }
  override_data {
    target = data.aws_secretsmanager_secret.hf_token
    values = { arn = "arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf" }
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
    target = aws_batch_compute_environment.groot
    # The ARN is known only after apply; the test plans with it.
    override_during = plan
    values          = { arn = "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-gr00t-compute" }
  }

  assert {
    condition     = aws_ssm_parameter.scheduling_batch[0].name == "/physical-ai/scheduling/batch/gr00t" && aws_ssm_parameter.scheduling_batch[0].type == "String"
    error_message = "The component publishes /<project>/scheduling/batch/gr00t as a plain String."
  }
  assert {
    condition = jsondecode(nonsensitive(aws_ssm_parameter.scheduling_batch[0].value)) == {
      schema                  = "pai-scheduling-batch/1"
      component               = "gr00t"
      compute_environment_arn = "arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-gr00t-compute"
      job_queue_priority      = 1
      instance_type           = "g6e.4xlarge"
      gpus_per_instance       = 1
      ecr_repositories        = ["physical-ai/gr00t-training"]
      workloads               = ["gr00t"]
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
