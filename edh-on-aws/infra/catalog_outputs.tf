# =============================================================================
# What the job catalog publishes: PAI-owned, non-secret parameters under /<project_name>/edh/job-catalog, and the
# outputs of this root.
#
#   /<project_name>/edh/job-catalog         summary: the catalog digest, the buckets and the records URI, the front
#                                           door's prefix and log group, the read scopes, and every entry with its
#                                           state. `pai edh init --refresh` and the doctor read it.
#   /<project_name>/edh/job-catalog/<id>    one per enabled entry: version, digest, state and reason, the locked
#                                           image and contract, the Batch definition, queue, instance type and role,
#                                           and the resolved values an EKS front door needs for the entry's profile.
#
# Both use the Intelligent-Tiering tier, so a team catalog with many or large entries never fails the apply at the
# 4 KB limit of standard parameters.
# =============================================================================

locals {
  catalog_summary = {
    schema         = "pai.edh/job-catalog-deployment-v1"
    catalog_digest = try(tostring(local.catalog_lock.catalog_digest), null)
    buckets = {
      outputs  = local.catalog_outputs_bucket
      datasets = local.catalog_datasets_bucket
      models   = local.catalog_models_bucket
      records  = local.catalog_records_bucket
    }
    records_uri = local.catalog_records_uri
    batch = local.bfd_enabled ? {
      name_prefix = local.bfd_prefix
      log_group   = local.bfd_log_group_name
      queues      = { for k in local.bfd_component_keys : k => local.bfd_queue_name[k] }
    } : null
    scopes  = local.catalog_scopes
    entries = { for id in local.catalog_ids : id => { state = local.catalog_state[id], batch = local.catalog_batch_state[id] } }
  }

  catalog_published_ids = [for id in local.catalog_ids : id if local.catalog_state[id] != "off"]

  catalog_entry_document = {
    for id in local.catalog_published_ids : id => {
      schema  = "pai.edh/job-catalog-entry-v1"
      id      = id
      version = local.catalog_entry[id].version
      digest  = local.catalog_entry[id].digest
      marker  = local.catalog_entry[id].marker
      state   = local.catalog_state[id]
      detail  = local.catalog_detail[id]
      image = local.catalog_image[id] == null ? null : {
        uri               = local.catalog_image[id].uri
        tag_uri           = local.catalog_image_tag_uri[id]
        contract          = local.catalog_contract[id]
        deployed_contract = local.catalog_deployed_contract[id]
        features          = local.catalog_image[id].features
      }
      batch = local.catalog_entry[id].batch_component == "" ? null : {
        state         = local.catalog_batch_state[id]
        component     = local.catalog_entry[id].batch_component
        definition    = local.catalog_batch_state[id] == "deployed" ? "${local.bfd_prefix}${id}" : null
        queue         = local.catalog_batch_state[id] == "deployed" ? local.bfd_queue_name[local.catalog_entry[id].batch_component] : null
        instance_type = local.catalog_entry_instance_type[id]
        role_arn      = local.catalog_batch_state[id] == "deployed" ? local.bfd_role_arn[id] : null
      }
      # The entry's EKS profile values (the profiles input of modules/eks-front-door), and the objects its role may
      # read. No secret reference: EKS jobs get no Secrets Manager access.
      eks = contains(keys(local.catalog_eks_profile_values), id) ? merge(local.catalog_eks_profile_values[id], { reads_objects = local.catalog_reads_objects[id] }) : null
    }
  }

  catalog_front_door = {
    for id in local.catalog_ids : id => {
      state         = local.catalog_batch_state[id]
      detail        = local.catalog_detail[id]
      definition    = try(aws_batch_job_definition.catalog[id].name, null)
      revision      = try(aws_batch_job_definition.catalog[id].revision, null)
      arn           = try(aws_batch_job_definition.catalog[id].arn, null)
      queue         = try(aws_batch_job_definition.catalog[id].tags["pai:queue"], null)
      instance_type = try(aws_batch_job_definition.catalog[id].tags["pai:instance-type"], null)
      image         = try(local.catalog_image[id].uri, null)
      contract      = local.catalog_image[id] == null ? null : local.catalog_contract[id]
      role_arn      = try(aws_iam_role.catalog_job[id].arn, null)
    }
  }

  # EKS profile values in the shape of the profiles input of modules/eks-front-door: the job shape from the lock,
  # the image from the image lock, deploy-time values resolved here. env_defaults are the portal preset's settings
  # and the resolved input defaults (what a Batch definition carries in its environment); marker and run_contract
  # are the PAI_CATALOG and PAI_RUN_CONTRACT values.
  catalog_eks_profile_values = {
    for id in local.catalog_ids : id => {
      image             = local.catalog_image[id].uri
      tag_uri           = local.catalog_image_tag_uri[id]
      gpus              = local.catalog_entry[id].gpus
      cpu               = local.catalog_entry[id].eks_cpu
      memory_gib        = local.catalog_entry[id].eks_memory_gib
      shm_mib           = local.catalog_entry[id].shm_mib
      scratch_gib       = local.catalog_entry[id].scratch_gib
      pool              = local.catalog_entry[id].eks_pool
      max_runtime_s     = local.catalog_entry[id].max_runtime_s
      default_runtime_s = local.catalog_entry[id].default_runtime_s
      startup_s         = local.catalog_entry[id].startup_s
      args              = local.catalog_entry[id].cmd
      command           = local.catalog_contract[id] == "none" ? local.catalog_entry[id].entrypoint : []
      allow_command     = local.catalog_entry[id].allow_command
      # The run id and metadata of a catalog run (the front door's guard checks PAI_RUN_ID == the Job name), then the
      # entry's settings and inputs.
      allowed_env = sort(distinct(concat(["PAI_RUN_ID", "PAI_RUN_META"], [
        for n in concat(try(local.catalog_c[id].derived.env.settings, []), try(local.catalog_c[id].derived.env.inputs, [])) : tostring(n)
      ])))
      allow_unlisted_env = try(tobool(local.catalog_c[id].policy.allow_unlisted_env), false)
      constants          = local.catalog_constants_env[id]
      env_defaults       = merge(local.catalog_settings_env[id], local.catalog_input_env[id])
      outputs_env        = { for k, v in try(local.catalog_c[id].outputs.env, {}) : k => tostring(v) }
      contract           = local.catalog_contract[id]
      marker             = local.catalog_entry[id].marker
      run_contract       = local.catalog_contract[id] == "v1" ? local.catalog_run_contract[id] : null
    } if local.catalog_entry[id].has_eks && local.catalog_image[id] != null
  }
  catalog_eks_profiles = { for id, p in local.catalog_eks_profile_values : id => p if local.catalog_state[id] == "ok" }
}

resource "aws_ssm_parameter" "job_catalog" {
  count = local.catalog_active ? 1 : 0

  name        = "/${var.project_name}/edh/job-catalog"
  description = "PAI training-job catalog (edh-on-aws/infra): digest, buckets and the state of every entry."
  type        = "String"
  tier        = "Intelligent-Tiering"
  value       = jsonencode(local.catalog_summary)
  tags        = local.catalog_tags

  depends_on = [terraform_data.catalog_lock]

  lifecycle {
    precondition {
      condition     = var.project_name != "edh"
      error_message = "project_name must not be \"edh\": /edh/ in SSM Parameter Store belongs to EDH clusters."
    }
  }
}

resource "aws_ssm_parameter" "job_catalog_entry" {
  for_each = local.catalog_active ? toset(local.catalog_published_ids) : toset([])

  name        = "/${var.project_name}/edh/job-catalog/${each.key}"
  description = "PAI training-job catalog entry ${each.key} (edh-on-aws/infra)."
  type        = "String"
  tier        = "Intelligent-Tiering"
  value       = jsonencode(local.catalog_entry_document[each.key])
  tags        = local.catalog_tags

  depends_on = [terraform_data.catalog_lock]

  lifecycle {
    precondition {
      condition     = length(jsonencode(local.catalog_entry_document[each.key])) <= 8192
      error_message = "The published document of catalog entry ${each.key} is larger than 8 KB, the limit of a parameter."
    }
  }
}

output "catalog_front_door" {
  description = "Per catalog entry: its Batch state (deployed, or why not) with what to do, and for a deployed entry the job definition (name, revision, ARN), queue, instance type, image digest, run contract and role."
  value       = local.catalog_active ? local.catalog_front_door : null
}

output "catalog_cli_settings" {
  description = "Team settings for the pai CLI (config.json edh block), as `pai edh init --refresh` writes them from /<project_name>/edh/job-catalog."
  value = local.catalog_active ? {
    batch = {
      namePrefix   = local.bfd_prefix
      logGroup     = local.bfd_enabled ? local.bfd_log_group_name : null
      defaultQueue = local.bfd_default_queue_key != null ? local.bfd_queue_name[local.bfd_default_queue_key] : null
    }
    runs = {
      recordsBucket = local.catalog_records_bucket
      outputsBucket = local.catalog_outputs_bucket
    }
    catalog = {
      lock = var.catalog_lock_path == null ? "edh-on-aws/catalog/catalog.lock.json" : var.catalog_lock_path
    }
  } : null
}

output "catalog_eks_profiles" {
  description = "JSON: per catalog entry with an EKS backend and nothing missing, the values of its EKS profile that come from this root."
  value       = local.catalog_active ? jsonencode(local.catalog_eks_profiles) : null
}

output "runs_read_policy_arn" {
  description = "The unattached read policy for the run records and run outputs, which the one-time setup may attach to EDH's desktop role."
  value       = local.catalog_active ? local.runs_read_policy_arn : null
}
