# =============================================================================
# Job roles of the catalog entries on the Batch front door: one PAI-owned role per deployed entry,
# <prefix>job-<entry id> under the IAM path /<project_name>/, assumable only by ECS tasks of this account and
# Region, with a policy compiled from the entry's declarations (modules/catalog-iam):
#   * its own outputs (s3://<checkpoints bucket>/edh-runs/<entry>/*) and run records;
#   * what its inputs declare: the named read scopes, and the outputs of the entries that produce the artifact
#     kinds it accepts;
#   * the staged objects its constants name (model archives), the secrets configured for it (only by ARN), the
#     customer-managed keys of those buckets and secrets through S3 and Secrets Manager;
#   * batch:DescribeJobs when catalog_records_verify_owner (own owner tag; no resource-level permission exists).
# Never: role passing, object deletion, ECR (the compute environment's instance role pulls the images).
#
# These roles set what correctly written catalog code uses. They do not narrow what any code in a job can reach:
# a job also runs on the component's compute environment, whose instance role stays reachable from the container.
# The run-records bucket refuses writes from everything but these roles (run_records.tf).
#
# Removing an entry deletes its role: do it only while no run of that entry is active, because a running job loses
# the role's credential refresh.
# =============================================================================

locals {
  catalog_role_path = "/${var.project_name}/"
  catalog_role_name = { for id in local.catalog_batch_ids : id => "${local.bfd_prefix}job-${id}" }

  # ECS assumes the role for the job's task; the source conditions keep other accounts' tasks out.
  catalog_role_trust_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "EcsTasksOfThisAccountAndRegion"
        Effect    = "Allow"
        Principal = { Service = "ecs-tasks.amazonaws.com" }
        Action    = "sts:AssumeRole"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.bfd_account }
          ArnLike      = { "aws:SourceArn" = "arn:${local.bfd_partition}:ecs:${local.bfd_region}:${local.bfd_account}:*" }
        }
      },
    ]
  })
}

module "catalog_iam" {
  source = "../modules/catalog-iam"

  lock       = { entries = local.catalog_entries }
  entry_ids  = local.catalog_batch_ids
  mode       = "batch"
  partition  = local.bfd_partition
  dns_suffix = data.aws_partition.batch_front_door.dns_suffix
  region     = local.bfd_region
  account_id = local.bfd_account
  buckets = {
    outputs = local.catalog_outputs_bucket == null ? "unset" : local.catalog_outputs_bucket
    models  = local.catalog_models_bucket
    records = local.catalog_records_bucket
  }
  scopes        = local.catalog_scopes
  reads_objects = { for id in local.catalog_batch_ids : id => local.catalog_reads_objects[id] }
  secret_arns   = { for id in local.catalog_batch_ids : id => values(local.catalog_secret_env[id]) }
  kms_key_arns  = compact(concat(var.catalog_kms_key_arns, [var.catalog_records_kms_key_arn]))
  verify_owner  = var.catalog_records_verify_owner
}

resource "aws_iam_role" "catalog_job" {
  for_each = toset(local.catalog_batch_ids)

  name               = local.catalog_role_name[each.key]
  path               = local.catalog_role_path
  description        = "Job role of PAI catalog entry ${each.key} on the EDH Batch front door: its own outputs and run records, and what its inputs declare."
  assume_role_policy = local.catalog_role_trust_policy
  tags               = merge(local.bfd_tags, { "pai:workload" = each.key })

  lifecycle {
    precondition {
      condition     = length(local.catalog_role_name[each.key]) <= 64
      error_message = "The job role name ${local.catalog_role_name[each.key]} is longer than IAM's 64 characters: shorten batch_front_door_name_prefix."
    }
  }
}

resource "aws_iam_role_policy" "catalog_job" {
  for_each = toset(local.catalog_batch_ids)

  name   = "pai-catalog-entry"
  role   = aws_iam_role.catalog_job[each.key].id
  policy = module.catalog_iam.policies[each.key]

  lifecycle {
    precondition {
      condition     = length(module.catalog_iam.policies[each.key]) <= 10240
      error_message = "The compiled policy of catalog entry ${each.key} is longer than IAM's 10240 characters for a role's inline policies: it reads from too many producers or scopes."
    }
  }
}
