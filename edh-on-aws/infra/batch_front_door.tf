# =============================================================================
# EDH Batch front door (optional, enable_batch_front_door = true)
#
# Lets EDH users run the PAI training-job catalog through EDH's "AWS Batch Containers" pages, its REST API or
# `pai edh run`, without AWS credentials of their own. EDH lists only Batch queues and job definitions tagged
# edh:visibility:<cluster_id> = true, submits them with its controller role, and tags every job with the
# submitting EDH user (edh:JobOwner), taken from the user's authenticated EDH session.
#
# What this file creates (all PAI-owned, all tagged pai:protected = true, all named <prefix>*, prefix pai-...):
#   * one job queue per PAI Batch component that is deployed: every component root that creates a Batch compute
#     environment publishes /<project_name>/scheduling/batch/<component> (isaac-lab-on-aws, isaac-gr00t-on-aws),
#     and the queue <prefix><component> reuses that compute environment at the priority of the component's own
#     queue. batch_front_door_queues adds or overrides components by hand;
#   * one job definition per deployable catalog entry (catalog.tf decides which), <prefix><entry id>, with the
#     entry's own job role (catalog_roles.tf) and its image pinned by digest;
#   * a log group for the catalog jobs;
#   * the submit policy for EDH's controller role, created UNATTACHED. EDH's own controller policy allows
#     batch:SubmitJob on edh-* names only, so the one-time setup attaches this policy, once (step OP-I2). PAI never
#     attaches it and never touches an EDH role.
#
# The submit policy is stable: it names the queues and job-definition revisions by the name prefix, and allows
# them only while they carry the visibility and pai:protected tags. Adding a component, a queue or a catalog entry
# therefore never changes it, and the one-time attachment stays valid. AWS Batch evaluates job-definition tags only
# when a submission names a revision, so a submission by bare name is denied; the EDH portal and the CLI both send
# the revision ARN. Nothing here lets EDH pass roles, register definitions or change queues: the job role of a run
# comes from its registered definition.
#
# Teardown: remove a component from the front door first (apply this root without it, or with
# batch_front_door_components narrowed), then destroy the component's root. AWS Batch cannot delete a compute
# environment that a queue still uses.
# =============================================================================

data "aws_caller_identity" "batch_front_door" {}
data "aws_partition" "batch_front_door" {}
data "aws_region" "batch_front_door" {}

# What the PAI component roots publish. A missing path is an empty result, not an error, so the front door follows
# what is deployed.
data "aws_ssm_parameters_by_path" "pai_batch" {
  count = var.enable_batch_front_door ? 1 : 0

  path      = "/${var.project_name}/scheduling/batch"
  recursive = false
}

locals {
  bfd_enabled   = var.enable_batch_front_door
  bfd_prefix    = var.batch_front_door_name_prefix != null ? var.batch_front_door_name_prefix : "pai-${var.environment}-"
  bfd_account   = data.aws_caller_identity.batch_front_door.account_id
  bfd_partition = data.aws_partition.batch_front_door.partition
  bfd_region    = data.aws_region.batch_front_door.region

  bfd_visibility_tag_key = "edh:visibility:${var.edh_cluster_id}"

  # Tags on everything here. pai:protected is the key of the guardrail deny that the one-time setup attaches to
  # EDH's roles. No edh:ClusterId or edh:JobOwner: those are EDH's own keys.
  bfd_tags = {
    Project         = var.project_name
    Environment     = var.environment
    Component       = "edh-batch-front-door"
    "pai:protected" = "true"
  }
  # Only queues and job definitions carry the visibility tag. Its value must be exactly "true": the submit
  # policy compares it case-sensitively.
  bfd_visible_tags = merge(local.bfd_tags, { (local.bfd_visibility_tag_key) = "true" })

  bfd_log_group_name = "/aws/batch/${local.bfd_prefix}front-door"

  # --- Components: what is published, narrowed by batch_front_door_components, plus the explicit queues ---

  bfd_discovery_path = "/${var.project_name}/scheduling/batch"
  # The provider marks by-path values sensitive; these are non-secret String parameters that PAI writes.
  bfd_published = local.bfd_enabled ? zipmap(
    [for n in data.aws_ssm_parameters_by_path.pai_batch[0].names : trimprefix(n, "${local.bfd_discovery_path}/")],
    nonsensitive(data.aws_ssm_parameters_by_path.pai_batch[0].values)
  ) : {}
  bfd_published_doc = { for k, v in local.bfd_published : k => try(jsondecode(v), null) }
  bfd_published_valid = {
    for k, d in local.bfd_published_doc : k => {
      compute_environment_arns = [tostring(d.compute_environment_arn)]
      priority                 = try(tonumber(d.job_queue_priority), null)
      instance_type            = try(tostring(d.instance_type), null)
      gpus_per_instance        = try(tonumber(d.gpus_per_instance), null)
      ecr_repositories         = try([for r in d.ecr_repositories : tostring(r)], [])
      source                   = "published"
    }
    if try(d.schema, "") == "pai-scheduling-batch/1" && try(d.component, "") == k &&
    can(regex("^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$", k)) &&
    can(regex("^arn:aws[a-z-]*:batch:[a-z0-9-]+:[0-9]{12}:compute-environment/[A-Za-z0-9_-]{1,128}$", d.compute_environment_arn)) &&
    !can(regex(":compute-environment/edh-", d.compute_environment_arn))
  }
  bfd_published_invalid = sort([for k in keys(local.bfd_published) : k if !contains(keys(local.bfd_published_valid), k)])
  bfd_published_selected = {
    for k, c in local.bfd_published_valid : k => c
    if var.batch_front_door_components == null ? true : contains(var.batch_front_door_components, k)
  }
  bfd_overrides = {
    for k, q in(local.bfd_enabled ? var.batch_front_door_queues : {}) : k => {
      compute_environment_arns = q.compute_environment_arns
      priority                 = q.priority != null ? q.priority : try(local.bfd_published_valid[k].priority, null)
      instance_type            = q.instance_type != null ? q.instance_type : try(local.bfd_published_valid[k].instance_type, null)
      gpus_per_instance        = q.gpus_per_instance != null ? q.gpus_per_instance : try(local.bfd_published_valid[k].gpus_per_instance, null)
      ecr_repositories         = q.ecr_repositories != null ? q.ecr_repositories : try(local.bfd_published_valid[k].ecr_repositories, [])
      source                   = "override"
    }
  }
  bfd_components     = merge(local.bfd_published_selected, local.bfd_overrides)
  bfd_component_keys = sort(keys(local.bfd_components))
  bfd_queue_name     = { for k in local.bfd_component_keys : k => "${local.bfd_prefix}${k}" }

  # Never above the component's own queue by default: both queues share the compute environment and its max_vcpus.
  bfd_queue_priority = {
    for k in local.bfd_component_keys : k => (
      var.batch_front_door_queue_priority != null ? var.batch_front_door_queue_priority :
      local.bfd_components[k].priority != null ? local.bfd_components[k].priority : 1
    )
  }

  # AWS Batch keeps an unplaceable job RUNNABLE forever (for example vCPU or memory overrides above the instance),
  # and on a FIFO queue it blocks every later job. These two reasons support automatic cancellation; capacity
  # waits are left alone.
  bfd_unschedulable_reasons = ["MISCONFIGURATION:COMPUTE_ENVIRONMENT_MAX_RESOURCE", "MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT"]

  bfd_default_queue_key = length(local.bfd_component_keys) == 1 ? local.bfd_component_keys[0] : null
}

# --- Job queues on the PAI compute environments ---

resource "aws_batch_job_queue" "batch_front_door" {
  for_each = toset(local.bfd_component_keys)

  name     = local.bfd_queue_name[each.key]
  state    = "ENABLED"
  priority = local.bfd_queue_priority[each.key]

  dynamic "compute_environment_order" {
    for_each = local.bfd_components[each.key].compute_environment_arns
    content {
      order               = compute_environment_order.key + 1
      compute_environment = compute_environment_order.value
    }
  }

  dynamic "job_state_time_limit_action" {
    for_each = local.bfd_unschedulable_reasons
    content {
      action           = "CANCEL"
      max_time_seconds = var.batch_front_door_unschedulable_cancel_seconds
      reason           = job_state_time_limit_action.value
      state            = "RUNNABLE"
    }
  }

  # No scheduling policy: EDH never sends a share identifier, and a fair-share queue refuses such submissions.
  tags = merge(local.bfd_visible_tags, { Name = local.bfd_queue_name[each.key] })

  lifecycle {
    precondition {
      condition = alltrue([
        for arn in local.bfd_components[each.key].compute_environment_arns :
        split(":", arn)[3] == local.bfd_region && split(":", arn)[4] == local.bfd_account
      ])
      error_message = "Front-door component ${each.key}: every compute environment must be in this account and Region (${local.bfd_region}); EDH submits only in its own account and Region."
    }
  }
}

# --- Log group of the catalog jobs ---

resource "aws_cloudwatch_log_group" "batch_front_door" {
  count = local.bfd_enabled ? 1 : 0

  name              = local.bfd_log_group_name
  retention_in_days = var.batch_front_door_log_retention_days
  tags              = local.bfd_tags
}

# --- Job definitions of the deployable catalog entries (single node only: EDH sends container overrides only) ---

locals {
  bfd_role_arn = {
    for id in local.catalog_batch_ids : id => "arn:${local.bfd_partition}:iam::${local.bfd_account}:role${local.catalog_role_path}${local.bfd_prefix}job-${id}"
  }

  # The definition's environment: the portal preset's settings (so a portal user who changes nothing gets the cheap
  # shape), resolved input defaults, the entry's constants and secret references, then the run-contract markers.
  # Later maps win. The run's maximum runtime is not a constant: the CLI sends it per run, and the run contract
  # carries the entry's cap and the portal preset's runtime.
  bfd_definition_env = {
    for id in local.catalog_batch_ids : id => merge(
      local.catalog_settings_env[id],
      local.catalog_input_env[id],
      local.catalog_constants_env[id],
      local.catalog_secret_env[id],
      {
        PAI_EDH_PROFILE = id
        PAI_BACKEND     = "batch"
        PAI_CATALOG     = local.catalog_entry[id].marker
      },
      { for k, v in { PAI_RUN_CONTRACT = local.catalog_run_contract[id] } : k => v if local.catalog_contract[id] == "v1" },
    )
  }

  bfd_container_properties = {
    for id in local.catalog_batch_ids : id => jsonencode({
      for k, v in {
        image      = local.catalog_image[id].uri
        command    = length(local.catalog_entry[id].cmd) > 0 ? local.catalog_entry[id].cmd : null
        jobRoleArn = local.bfd_role_arn[id]
        resourceRequirements = concat(
          local.catalog_entry[id].gpus > 0 ? [{ type = "GPU", value = tostring(local.catalog_entry[id].gpus) }] : [],
          [
            { type = "VCPU", value = tostring(local.catalog_entry[id].vcpus) },
            { type = "MEMORY", value = tostring(local.catalog_entry[id].memory_mib) },
          ],
        )
        environment = [for name in sort(keys(local.bfd_definition_env[id])) : { name = name, value = local.bfd_definition_env[id][name] }]
        linuxParameters = {
          for lk, lv in {
            # PID 1 is the container runtime's init process: it forwards signals and reaps zombies.
            initProcessEnabled = true
            sharedMemorySize   = local.catalog_entry[id].shm_mib > 0 ? local.catalog_entry[id].shm_mib : null
          } : lk => lv if lv != null
        }
        ulimits = length(local.catalog_entry[id].ulimits) > 0 ? local.catalog_entry[id].ulimits : null
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            "awslogs-group"         = local.bfd_log_group_name
            "awslogs-region"        = local.bfd_region
            "awslogs-stream-prefix" = id
          }
        }
      } : k => v if v != null
    })
  }

  bfd_retry_rules = [
    { on_status_reason = "Host EC2*", on_reason = null, action = "RETRY" },
    { on_status_reason = null, on_reason = "*", action = "EXIT" },
  ]

  # AWS Batch fails a job whose job and definition tags together exceed 50, and EDH adds two per job; the project
  # keeps definitions at 12 tags or fewer.
  bfd_definition_tag_count = length(local.bfd_visible_tags) + 3
}

resource "aws_batch_job_definition" "catalog" {
  for_each = toset(local.catalog_batch_ids)

  name                  = "${local.bfd_prefix}${each.key}"
  type                  = "container"
  platform_capabilities = ["EC2"]
  # No tag propagation: with it, AWS Batch counts the definition's tags as tags that EDH's controller role puts
  # on the new job, and the submit policy lets EDH set only edh:ClusterId and edh:JobOwner (a real submission was
  # refused with AccessDenied). The owner stays on the job itself, where the run wrapper reads it.
  propagate_tags = false
  # A new revision replaces the previous one, so EDH's list shows one revision per entry; submitted jobs keep
  # running on the revision they were submitted with.
  deregister_on_new_revision = true
  container_properties       = local.bfd_container_properties[each.key]

  retry_strategy {
    attempts = local.catalog_entry[each.key].batch_retry ? 2 : 1

    dynamic "evaluate_on_exit" {
      for_each = local.catalog_entry[each.key].batch_retry ? local.bfd_retry_rules : []
      content {
        on_status_reason = evaluate_on_exit.value.on_status_reason
        on_reason        = evaluate_on_exit.value.on_reason
        action           = evaluate_on_exit.value.action
      }
    }
  }

  # The portal preset's runtime. It applies only to submissions that send no timeout: the CLI always sends one,
  # and EDH sends 24 hours for an empty "Execution timeout", which the run wrapper then bounds by the same
  # portal-preset runtime.
  timeout {
    attempt_duration_seconds = local.catalog_entry[each.key].default_runtime_s
  }

  tags = merge(local.bfd_visible_tags, {
    "pai:instance-type" = coalesce(local.bfd_components[local.catalog_entry[each.key].batch_component].instance_type, "unknown")
    "pai:queue"         = local.bfd_queue_name[local.catalog_entry[each.key].batch_component]
    "pai:workload"      = each.key
  })

  depends_on = [aws_cloudwatch_log_group.batch_front_door, aws_iam_role_policy.catalog_job]

  lifecycle {
    precondition {
      condition = contains(
        local.bfd_components[local.catalog_entry[each.key].batch_component].ecr_repositories,
        local.catalog_image_repository[each.key]
      )
      error_message = "Catalog entry ${each.key}: its image is in repository ${local.catalog_image_repository[each.key]}, which the compute environment of component ${local.catalog_entry[each.key].batch_component} cannot pull (it pulls ${join(", ", local.bfd_components[local.catalog_entry[each.key].batch_component].ecr_repositories)}), so its jobs would fail at the image pull after a cold start. Lock an image of one of those repositories (pai edh admin catalog images --repository <image key>=<repository>), or set ecr_repositories of the component in batch_front_door_queues."
    }
    precondition {
      condition     = local.catalog_image_registry[each.key] == local.catalog_registry
      error_message = "Catalog entry ${each.key}: its image must be in this account's ECR registry in this Region (${local.catalog_registry}), not ${local.catalog_image_registry[each.key]}."
    }
    precondition {
      condition     = local.bfd_definition_tag_count <= 12
      error_message = "Catalog entry ${each.key}: the definition would carry ${local.bfd_definition_tag_count} tags; the front door keeps definitions at 12 tags or fewer, because EDH adds two per job and AWS Batch fails a job above 50."
    }
    precondition {
      condition     = local.catalog_contract[each.key] != "v1" || length(local.catalog_run_contract[each.key]) <= 2048
      error_message = "Catalog entry ${each.key}: its run contract (PAI_RUN_CONTRACT) is ${length(local.catalog_run_contract[each.key])} characters, more than 2048. Shorten the entry's output templates or observation patterns."
    }
    precondition {
      condition     = try(local.catalog_entry[each.key].default_runtime_s >= 60 && local.catalog_entry[each.key].default_runtime_s <= 86400, false)
      error_message = "Catalog entry ${each.key}: the portal preset's max_runtime must be from 60 seconds to 24 hours."
    }
  }
}

# --- Submit policy for EDH's controller role: created here, attached once in the one-time setup (OP-I2) ---

locals {
  bfd_submit_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "SubmitToPaiFrontDoor"
        Effect = "Allow"
        Action = "batch:SubmitJob"
        # PAI front-door queues and job-definition revisions (name:revision) by the name prefix, so the document
        # does not change when components, queues or catalog entries come and go. The tags gate every resource.
        Resource = [
          "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-queue/${local.bfd_prefix}*",
          "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-definition/${local.bfd_prefix}*:*",
        ]
        Condition = {
          StringEquals = {
            "aws:ResourceTag/${local.bfd_visibility_tag_key}" = "true"
            "aws:ResourceTag/pai:protected"                   = "true"
          }
        }
      },
      {
        # SubmitJob also authorizes the job definition by its name alone (resource type job-definition, ARN
        # without the revision), which supports no condition keys, so it cannot carry the tag gate. The name prefix
        # limits it to PAI definitions; the revision itself stays gated by the statement above. Without this, AWS
        # Batch refused every submission through EDH with AccessDenied (found on a live cluster).
        Sid      = "SubmitPaiDefinitionsByName"
        Effect   = "Allow"
        Action   = "batch:SubmitJob"
        Resource = "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-definition/${local.bfd_prefix}*"
      },
      {
        # SubmitJob also authorizes the new job resource and the tags EDH writes on it. Limited to exactly EDH's
        # two job tags for this cluster.
        Sid      = "TagJobsSubmittedThroughEdh"
        Effect   = "Allow"
        Action   = ["batch:SubmitJob", "batch:TagResource"]
        Resource = "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job/*"
        Condition = {
          StringEquals = {
            "aws:RequestTag/edh:ClusterId" = var.edh_cluster_id
          }
          "ForAllValues:StringEquals" = {
            "aws:TagKeys" = ["edh:ClusterId", "edh:JobOwner"]
          }
        }
      },
      {
        # AWS Batch checks the tagging of a submitted job (batch:TagResource) against every resource of the request,
        # the job queue and the job definition too, and without the request-tag context there (live submissions
        # were refused with "not authorized to perform: batch:TagResource on resource: ...:job-definition/<name>:
        # <revision>", then "...:job-queue/<name>"). Only the tag keys can be limited here: EDH's two job tags, on
        # PAI queues and definitions only.
        Sid    = "TagCheckOnPaiQueuesAndDefinitions"
        Effect = "Allow"
        Action = "batch:TagResource"
        Resource = [
          "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-queue/${local.bfd_prefix}*",
          "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-definition/${local.bfd_prefix}*",
          "arn:${local.bfd_partition}:batch:${local.bfd_region}:${local.bfd_account}:job-definition/${local.bfd_prefix}*:*",
        ]
        Condition = {
          "ForAllValues:StringEquals" = {
            "aws:TagKeys" = ["edh:ClusterId", "edh:JobOwner"]
          }
        }
      },
    ]
  }

  batch_front_door_submit_policy_json = jsonencode(local.bfd_submit_policy)
  bfd_submit_policy_revision          = substr(sha256(local.batch_front_door_submit_policy_json), 0, 8)
}

resource "aws_iam_policy" "batch_front_door_submit" {
  count = local.bfd_enabled ? 1 : 0

  # The document depends only on the partition, Region, account, name prefix and cluster id, so it is attached
  # once. A real change (a new EDH cluster, another prefix) creates a new revision (new name) next to the old one,
  # so an attached policy is never edited in place; deleting the old revision fails while EDH's role still carries
  # it, which is the intended stop until an EDH administrator has swapped the attachment.
  name        = "${local.bfd_prefix}edh-batch-submit-${var.edh_cluster_id}-${local.bfd_submit_policy_revision}"
  path        = "/${var.project_name}/"
  description = "Lets EDH cluster ${var.edh_cluster_id} submit to the PAI Batch front door. Attached in the one-time setup (step OP-I2); never attached by PAI."
  policy      = local.batch_front_door_submit_policy_json
  tags        = local.bfd_tags

  lifecycle {
    create_before_destroy = true
    # The description is informational: a reworded one must not replace a policy that EDH's role carries.
    ignore_changes = [description]
  }
}

# --- Warnings (never block plan or apply) ---

check "batch_front_door_components" {
  assert {
    condition     = !local.bfd_enabled || length(local.bfd_component_keys) > 0
    error_message = "The Batch front door is on, but no PAI Batch component is published under /${var.project_name}/scheduling/batch/ and batch_front_door_queues is empty, so EDH users see no PAI queue. Deploy isaac-lab-on-aws or isaac-gr00t-on-aws with enable_batch = true (each publishes its compute environment), then apply this root again."
  }
}

check "batch_front_door_published_parameters" {
  assert {
    condition     = length(local.bfd_published_invalid) == 0
    error_message = "Ignored under /${var.project_name}/scheduling/batch/ (not a pai-scheduling-batch/1 document for its own component, or a compute environment that EDH owns): ${join(", ", local.bfd_published_invalid)}."
  }
}

check "batch_front_door_component_filter" {
  assert {
    condition = var.batch_front_door_components == null ? true : length(setsubtract(
      var.batch_front_door_components, concat(keys(local.bfd_published_valid), keys(var.batch_front_door_queues))
    )) == 0
    error_message = "batch_front_door_components names components that are not published: ${var.batch_front_door_components == null ? "" : join(", ", setsubtract(var.batch_front_door_components, concat(keys(local.bfd_published_valid), keys(var.batch_front_door_queues))))}. They get no queue."
  }
}

# --- Outputs ---

output "batch_front_door" {
  description = "The Batch front door: queues per component, job definitions of the catalog entries (revision ARNs), log group, the unattached submit policy, and the defaults for the pai CLI (edh.batch in config.json)."
  value = {
    enabled     = local.bfd_enabled
    name_prefix = local.bfd_prefix
    queues = {
      for k, q in aws_batch_job_queue.batch_front_door : k => {
        name     = q.name
        arn      = q.arn
        priority = q.priority
        source   = local.bfd_components[k].source
      }
    }
    job_definitions = {
      for k, d in aws_batch_job_definition.catalog : k => {
        name          = d.name
        revision      = d.revision
        arn           = d.arn
        queue         = d.tags["pai:queue"]
        instance_type = d.tags["pai:instance-type"]
      }
    }
    log_group          = length(aws_cloudwatch_log_group.batch_front_door) > 0 ? aws_cloudwatch_log_group.batch_front_door[0].name : null
    submit_policy_name = length(aws_iam_policy.batch_front_door_submit) > 0 ? aws_iam_policy.batch_front_door_submit[0].name : null
    submit_policy_arn  = length(aws_iam_policy.batch_front_door_submit) > 0 ? aws_iam_policy.batch_front_door_submit[0].arn : null
    cli_settings = {
      default_queue = local.bfd_default_queue_key != null ? local.bfd_queue_name[local.bfd_default_queue_key] : null
      name_prefix   = local.bfd_prefix
      log_group     = local.bfd_log_group_name
    }
  }
}

output "batch_front_door_submit_policy_json" {
  description = "The IAM policy document that the one-time setup attaches to EDH's controller role (step OP-I2), as JSON. PAI never attaches it."
  value       = local.bfd_enabled ? local.batch_front_door_submit_policy_json : null
}

output "batch_front_door_allowed_users_overlay" {
  description = "The AllowedUsers feature-flag overlay that the one-time setup writes only on an EDH cluster with non-PAI users (step OP-C5): parameter name and JSON value. Not applicable while batch_allowed_users is empty, the recommended setup on a PAI-dedicated cluster."
  value = local.bfd_enabled ? {
    parameter_name = "/edh/${var.edh_cluster_id}/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers"
    value          = jsonencode(var.batch_allowed_users)
    applicable     = length(var.batch_allowed_users) > 0
  } : null
}
