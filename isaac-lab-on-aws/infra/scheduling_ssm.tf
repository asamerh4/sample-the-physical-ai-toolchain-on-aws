# =============================================================================
# SCHEDULING METADATA: publish the Batch compute environment for job front doors (only with enable_batch)
# =============================================================================
# Publishes one non-secret String parameter, /<project_name>/scheduling/batch/isaac-lab, that describes the compute
# environment of batch.tf. A job front door, such as the EDH Batch front door in edh-on-aws/infra, reads every
# parameter under /<project_name>/scheduling/batch/ and adds its own job queue on each published compute
# environment, at the priority of this component's queue. Nothing here changes the compute environment, its queue
# or any other resource; without a front door the parameter is unused.
#
# Teardown with a front door: remove this component from the front door first (apply edh-on-aws/infra without
# it), then destroy this root. AWS Batch cannot delete a compute environment that another queue still uses.
# =============================================================================

# GPU count of the instance type, from EC2's own description (read only).
data "aws_ec2_instance_type" "batch" {
  count         = var.enable_batch ? 1 : 0
  instance_type = var.batch_instance_type
}

resource "aws_ssm_parameter" "scheduling_batch" {
  count = var.enable_batch ? 1 : 0

  name        = "/${var.project_name}/scheduling/batch/isaac-lab"
  description = "Isaac Lab Batch compute environment, for job front doors (isaac-lab-on-aws)"
  type        = "String"
  value = jsonencode({
    schema                  = "pai-scheduling-batch/1"
    component               = "isaac-lab"
    compute_environment_arn = aws_batch_compute_environment.rl[0].arn
    job_queue_priority      = aws_batch_job_queue.rl[0].priority
    instance_type           = var.batch_instance_type
    gpus_per_instance       = sum(concat([0], [for g in data.aws_ec2_instance_type.batch[0].gpus : g.count]))
    # What the compute environment's instance role can pull (batch.tf); the Arena images live in this repository.
    ecr_repositories = ["${var.project_name}/isaac-lab"]
    workloads        = ["isaac-lab", "arena"]
  })

  lifecycle {
    precondition {
      condition     = var.project_name != "edh"
      error_message = "project_name must not be \"edh\": /edh/ in SSM Parameter Store belongs to EDH clusters."
    }
  }

  tags = {
    Project     = var.project_name
    Environment = var.environment
    Component   = "isaac-lab"
  }
}
