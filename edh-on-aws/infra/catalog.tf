# =============================================================================
# The training-job catalog: what EDH users can run, rendered from the catalog lock (optional; on with the Batch
# front door or enable_job_catalog).
#
# Source of truth: edh-on-aws/catalog/catalog.lock.json, which `pai edh catalog compile` writes from the YAML
# sources and which is committed, or a team's own lock (catalog_lock_path). This root reads only that JSON and the
# image lock (catalog_images, which `pai edh admin catalog images --write-lock` writes into the git-ignored
# catalog-images.auto.tfvars.json). The compiler has already normalized every entry and derived what does not
# depend on the deployment (the portal preset's environment, input defaults, runtimes in seconds, the run-contract
# template); this file adds only what does: placeholders, images, components and fit. For every entry it decides
# whether it can be deployed, and why not:
#
#   off                   not enabled (catalog_enabled, else the entry's enabled_by_default)
#   needs-image           the entry's image key is not in the image lock
#   needs-change          the locked image lacks a feature label the entry requires
#   needs-adoption-value  a value only the adopter can supply is missing: an {adoption.*} constant, a required
#                         secret reference, or the outputs bucket
#   needs-contract        Batch: the entry needs the run contract (pai-run), and the locked image does not carry it
#   no-component          Batch: the entry's component has no front-door queue (not deployed, not published, or
#                         narrowed out by batch_front_door_components)
#   does-not-fit          Batch: the entry's resources do not fit the component's instance type
#
# A skipped entry never fails the plan: a check names what to set or deploy. What fails the plan is an administrator
# error: a file that is not a catalog lock, an entry edited by hand (its digest no longer matches), a lock that needs
# a newer checkout, an unknown id in catalog_enabled, or an all-or-none constant group of which only part resolves.
#
# Deploy-time placeholders are whole values, resolved through one map: {aws.region}, {outputs.bucket},
# {records.uri}, {foundation.datasets_bucket}, {foundation.models_bucket} and {adoption.<name>}. Nothing in the
# lock names an account, a Region, a bucket or an instance type; they come from this root and from the components.
# =============================================================================

locals {
  catalog_active = var.enable_batch_front_door || var.enable_job_catalog

  # --- The lock ---

  catalog_default_lock_path = "${path.module}/../catalog/catalog.lock.json"
  catalog_lock_path         = var.catalog_lock_path != null ? var.catalog_lock_path : local.catalog_default_lock_path
  catalog_lock_found        = local.catalog_active && fileexists(local.catalog_lock_path)
  catalog_lock_raw          = local.catalog_lock_found ? jsondecode(file(local.catalog_lock_path)) : null
  catalog_lock_schema_ok    = local.catalog_lock_raw == null ? true : try(local.catalog_lock_raw.schema, "") == "pai.edh/job-catalog-lock-v1"
  catalog_lock              = local.catalog_lock_found && local.catalog_lock_schema_ok ? local.catalog_lock_raw : null

  catalog_entries = try(local.catalog_lock.entries, {})
  catalog_ids     = sort(keys(local.catalog_entries))
  catalog_c       = { for id in local.catalog_ids : id => local.catalog_entries[id].compiled }

  # The lock must not need a newer checkout than this one (the CLI refuses it the same way).
  catalog_checkout_version = try(regex("(?m)^version\\s*=\\s*\"([0-9]+)\\.([0-9]+)\\.([0-9]+)", file("${path.module}/../../pyproject.toml")), null)
  catalog_lock_min_version = try(regex("^([0-9]+)\\.([0-9]+)\\.([0-9]+)$", tostring(local.catalog_lock.min_cli_version)), null)
  catalog_version_ok = local.catalog_lock_min_version == null || local.catalog_checkout_version == null ? true : (
    tonumber(local.catalog_lock_min_version[0]) * 1000000 + tonumber(local.catalog_lock_min_version[1]) * 1000 + tonumber(local.catalog_lock_min_version[2]) <=
    tonumber(local.catalog_checkout_version[0]) * 1000000 + tonumber(local.catalog_checkout_version[1]) * 1000 + tonumber(local.catalog_checkout_version[2])
  )

  # Tamper and drift evidence: the digest of every entry is recomputed here with Terraform's own JSON encoding,
  # which the compiler's canonical JSON matches byte for byte.
  catalog_digest_mismatch = [
    for id in local.catalog_ids : id
    if "sha256:${sha256(jsonencode(local.catalog_entries[id].compiled))}" != try(tostring(local.catalog_entries[id].digest), "")
  ]
  # What the compiler derives for every entry, and this root needs.
  catalog_underived = [
    for id in local.catalog_ids : id
    if !can(local.catalog_c[id].derived.runtime.default_runtime_s) || !can(local.catalog_c[id].derived.contract.outputs) ||
    !can(local.catalog_c[id].derived.portal_env) || !can(local.catalog_c[id].derived.input_defaults)
  ]

  catalog_default_ids = [for id in local.catalog_ids : id if try(tobool(local.catalog_c[id].enabled_by_default), false)]
  catalog_wanted_ids  = var.catalog_enabled == null ? local.catalog_default_ids : distinct(var.catalog_enabled)
  catalog_unknown_ids = [for id in local.catalog_wanted_ids : id if !contains(local.catalog_ids, id)]
  catalog_enabled_ids = sort([for id in local.catalog_wanted_ids : id if contains(local.catalog_ids, id)])

  # --- Buckets and deploy-time placeholders ---

  catalog_outputs_bucket  = try(coalesce(var.catalog_buckets.checkpoints, lookup(local.pai_foundation, "checkpoints-bucket", "")), null)
  catalog_datasets_bucket = try(coalesce(var.catalog_buckets.datasets, lookup(local.pai_foundation, "datasets-bucket", "")), null)
  catalog_models_bucket   = try(coalesce(var.catalog_buckets.models, lookup(local.pai_foundation, "models-bucket", "")), null)
  catalog_records_bucket  = "${var.project_name}-${var.environment}-run-records-${local.bfd_account}"
  catalog_records_uri     = "s3://${local.catalog_records_bucket}/v1"

  catalog_placeholders = {
    for k, v in merge(
      {
        "{aws.region}"                 = local.bfd_region
        "{outputs.bucket}"             = local.catalog_outputs_bucket
        "{records.uri}"                = local.catalog_records_uri
        "{foundation.datasets_bucket}" = local.catalog_datasets_bucket
        "{foundation.models_bucket}"   = local.catalog_models_bucket
      },
      { for name, value in var.catalog_adoption_values : "{adoption.${name}}" => value },
    ) : k => v if v != null && v != ""
  }
  # A whole-value placeholder, as the compiler defines it: braces around dotted lowercase names.
  catalog_placeholder_pattern = "^\\{[a-z][a-z0-9_]*(\\.[a-z0-9_-]+)+\\}$"
  # Where an adopter sets each placeholder that is not adoption-specific.
  catalog_placeholder_hints = {
    "{outputs.bucket}"             = "catalog_buckets.checkpoints (or deploy the Foundation)"
    "{foundation.datasets_bucket}" = "catalog_buckets.datasets (or deploy the Foundation)"
    "{foundation.models_bucket}"   = "catalog_buckets.models (or deploy the Foundation)"
  }

  # Named read scopes: the lock's, merged with catalog_s3_scopes, buckets resolved. A scope whose bucket does not
  # resolve grants nothing.
  catalog_scopes_merged = merge(
    {
      for name in keys(try(local.catalog_lock.scopes, {})) : name => {
        bucket = try(tostring(local.catalog_lock.scopes[name].bucket), null)
        prefix = try(tostring(local.catalog_lock.scopes[name].prefix), "")
      }
    },
    {
      for name, s in var.catalog_s3_scopes : name => {
        bucket = s.bucket != null ? s.bucket : try(tostring(local.catalog_lock.scopes[name].bucket), null)
        prefix = s.prefix
      }
    },
  )
  catalog_scopes = {
    for name, s in local.catalog_scopes_merged : name => {
      bucket = can(regex(local.catalog_placeholder_pattern, s.bucket)) ? local.catalog_placeholders[s.bucket] : s.bucket
      prefix = s.prefix
    }
    if s.bucket != null && (can(regex(local.catalog_placeholder_pattern, s.bucket)) ? contains(keys(local.catalog_placeholders), s.bucket) : true)
  }

  # --- Each entry, normalized ---

  catalog_entry = {
    for id in local.catalog_ids : id => {
      version            = try(tonumber(local.catalog_entries[id].version), 0)
      digest             = try(tostring(local.catalog_entries[id].digest), "")
      origin             = try(tostring(local.catalog_entries[id].origin), "unknown")
      marker             = try(tostring(local.catalog_entries[id].marker), "v1/${try(tonumber(local.catalog_entries[id].version), 0)}/${substr(trimprefix(try(tostring(local.catalog_entries[id].digest), ""), "sha256:"), 0, 12)}")
      image_key          = try(tostring(local.catalog_c[id].image.key), "")
      intended_contract  = try(tostring(local.catalog_c[id].image.contract), "v1")
      requires_contract  = try(tobool(local.catalog_c[id].image.requires_contract), false) || length(try(local.catalog_c[id].entrypoint.entrypoint, [])) > 0
      requires_features  = try([for f in local.catalog_c[id].image.requires_features : tostring(f)], [])
      cmd                = try([for s in local.catalog_c[id].entrypoint.cmd : tostring(s)], [])
      entrypoint         = try([for s in local.catalog_c[id].entrypoint.entrypoint : tostring(s)], [])
      gpus               = try(tonumber(local.catalog_c[id].resources.gpus), 0)
      vcpus              = try(tonumber(local.catalog_c[id].resources.vcpus), 0)
      memory_mib         = try(tonumber(local.catalog_c[id].resources.memory_mib), 0)
      shm_mib            = try(tonumber(local.catalog_c[id].resources.shm_mib), 0)
      scratch_gib        = try(tonumber(local.catalog_c[id].resources.scratch_gib), 0)
      gpu_memory_min_gib = try(tonumber(local.catalog_c[id].resources.gpu_memory_min_gib), 0)
      rt_cores           = try(tobool(local.catalog_c[id].resources.rt_cores), false)
      ulimits = try([
        for u in local.catalog_c[id].resources.ulimits : { name = tostring(u.name), softLimit = tonumber(u.soft), hardLimit = tonumber(u.hard) }
      ], [])
      batch_component = try(tostring(local.catalog_c[id].backends.batch.component), "")
      batch_retry     = try(tobool(local.catalog_c[id].backends.batch.retry_on_host_failure), false)
      eks_pool        = try(tostring(local.catalog_c[id].backends.eks.pool), "gpu")
      eks_cpu         = try(tonumber(local.catalog_c[id].backends.eks.cpu), 0)
      eks_memory_gib  = try(tonumber(local.catalog_c[id].backends.eks.memory_gib), 0)
      has_eks         = try(tonumber(local.catalog_c[id].backends.eks.cpu), 0) > 0
      allow_command   = try(tobool(local.catalog_c[id].policy.allow_command_override), false)
      # Runtimes in seconds, as the compiler derived them: the entry's cap, the start-up allowance, the upload
      # grace (null: the run wrapper's default) and the portal preset's runtime.
      max_runtime_s     = try(tonumber(local.catalog_c[id].derived.runtime.max_runtime_s), null)
      startup_s         = try(tonumber(local.catalog_c[id].derived.runtime.startup_s), null)
      upload_grace_s    = try(tonumber(local.catalog_c[id].derived.runtime.upload_grace_s), null)
      default_runtime_s = try(tonumber(local.catalog_c[id].derived.runtime.default_runtime_s), null)
    }
  }

  # The portal preset's settings as the definition environment (rendered by the compiler).
  catalog_settings_env = {
    for id in local.catalog_ids : id => { for e in try(local.catalog_c[id].derived.portal_env, []) : tostring(e.name) => tostring(e.value) }
  }

  # Input defaults, which may be deploy-time placeholders. An unresolved default is dropped: the input then has to
  # be given per run, and a check names the value.
  catalog_input_defaults = {
    for id in local.catalog_ids : id => {
      for e in try(local.catalog_c[id].derived.input_defaults, []) : tostring(e.name) => {
        source = tostring(e.value)
        value  = can(regex(local.catalog_placeholder_pattern, tostring(e.value))) ? lookup(local.catalog_placeholders, tostring(e.value), null) : tostring(e.value)
      }
    }
  }
  catalog_input_env = {
    for id, defaults in local.catalog_input_defaults : id => { for name, d in defaults : name => d.value if d.value != null }
  }
  catalog_input_unresolved = {
    for id, defaults in local.catalog_input_defaults : id => [for name, d in defaults : "${name} (${d.source})" if d.value == null]
  }

  # Constants: literals, or whole-value placeholders resolved through the map.
  catalog_constants_state = {
    for id in local.catalog_ids : id => {
      for name in keys(try(local.catalog_c[id].constants, {})) : name => {
        source = tostring(local.catalog_c[id].constants[name])
        value = (can(regex(local.catalog_placeholder_pattern, tostring(local.catalog_c[id].constants[name])))
          ? lookup(local.catalog_placeholders, tostring(local.catalog_c[id].constants[name]), null)
        : tostring(local.catalog_c[id].constants[name]))
      }
    }
  }
  catalog_groups = {
    for id in local.catalog_ids : id => {
      for g in keys(try(local.catalog_c[id].constant_groups, {})) : g => {
        members  = [for m in local.catalog_c[id].constant_groups[g].members : tostring(m)]
        required = try(tobool(local.catalog_c[id].constant_groups[g].required), false)
        resolved = length([for m in local.catalog_c[id].constant_groups[g].members : m if try(local.catalog_constants_state[id][tostring(m)].value, null) != null])
      }
    }
  }
  catalog_grouped_constants = { for id, groups in local.catalog_groups : id => distinct(flatten([for g in values(groups) : g.members])) }
  # All or none: an optional group that resolves only in part is an administrator error (the workloads refuse a
  # partial set); an optional group that does not resolve at all is left out.
  catalog_partial_groups = flatten([
    for id in local.catalog_enabled_ids : [
      for name, g in local.catalog_groups[id] : "${id}: ${name} (${join(", ", g.members)})"
      if !g.required && g.resolved > 0 && g.resolved < length(g.members)
    ]
  ])
  catalog_constants_env = {
    for id in local.catalog_ids : id => { for name, c in local.catalog_constants_state[id] : name => c.value if c.value != null }
  }

  # Secret references: only the ARN reaches the job, in its *_SECRET_ID variable.
  catalog_secret_refs = {
    for id in local.catalog_ids : id => {
      for key in keys(try(local.catalog_c[id].secrets, {})) : key => {
        ref      = tostring(local.catalog_c[id].secrets[key].ref)
        env      = tostring(local.catalog_c[id].secrets[key].env)
        required = try(tobool(local.catalog_c[id].secrets[key].required), false)
      }
    }
  }
  catalog_secret_env = {
    for id, refs in local.catalog_secret_refs : id => { for key, s in refs : s.env => var.catalog_secrets[s.ref] if contains(keys(var.catalog_secrets), s.ref) }
  }

  # What only the adopter can supply and is missing, with where to set it.
  catalog_missing_sources = {
    for id in local.catalog_ids : id => sort(distinct(concat(
      [for name, c in local.catalog_constants_state[id] : c.source if c.value == null && !contains(local.catalog_grouped_constants[id], name)],
      flatten([
        for g in values(local.catalog_groups[id]) : [
          for m in g.members : try(local.catalog_constants_state[id][m].source, m) if try(local.catalog_constants_state[id][m].value, null) == null
        ] if g.required
      ]),
    )))
  }
  catalog_missing_values = {
    for id in local.catalog_ids : id => sort(distinct(concat(
      [
        for p in local.catalog_missing_sources[id] :
        startswith(p, "{adoption.") ? "catalog_adoption_values[\"${trimsuffix(trimprefix(p, "{adoption."), "}")}\"]" : lookup(local.catalog_placeholder_hints, p, p)
      ],
      [for key, s in local.catalog_secret_refs[id] : "catalog_secrets[\"${s.ref}\"]" if s.required && !contains(keys(var.catalog_secrets), s.ref)],
      local.catalog_outputs_bucket == null ? ["catalog_buckets.checkpoints (or deploy the Foundation)"] : [],
    )))
  }

  # Objects that reads_constants resolve to: the role may read exactly these, one object each.
  catalog_object_pattern = "^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/[^*?]*[^*?/]$"
  catalog_reads_objects = {
    for id in local.catalog_ids : id => sort([
      for name in try(local.catalog_c[id].reads_constants, []) : local.catalog_constants_env[id][tostring(name)]
      if can(regex(local.catalog_object_pattern, lookup(local.catalog_constants_env[id], tostring(name), "")))
    ])
  }
  catalog_bad_objects = flatten([
    for id in local.catalog_enabled_ids : [
      for name in try(local.catalog_c[id].reads_constants, []) : "${id}: ${tostring(name)} = ${local.catalog_constants_env[id][tostring(name)]}"
      if contains(keys(local.catalog_constants_env[id]), tostring(name)) && !can(regex(local.catalog_object_pattern, lookup(local.catalog_constants_env[id], tostring(name), "")))
    ]
  ])

  # warn_unless: a plan-time hint, for example GR00T without staged archives and without a token.
  catalog_warn_unless_unmet = [
    for id in local.catalog_enabled_ids : "${id}: ${try(tostring(local.catalog_c[id].warn_unless.message), "")}"
    if length(try(local.catalog_c[id].warn_unless.any_of, [])) > 0 && !anytrue([
      for x in try(local.catalog_c[id].warn_unless.any_of, []) : (
        startswith(x, "group:") ? try(local.catalog_groups[id][trimprefix(x, "group:")].resolved == length(local.catalog_groups[id][trimprefix(x, "group:")].members), false) :
        startswith(x, "secret:") ? try(contains(keys(var.catalog_secrets), local.catalog_secret_refs[id][trimprefix(x, "secret:")].ref), false) :
        false
      )
    ])
  ]

  # --- Images ---

  catalog_image             = { for id in local.catalog_ids : id => lookup(var.catalog_images, local.catalog_entry[id].image_key, null) }
  catalog_registry          = "${local.bfd_account}.dkr.ecr.${local.bfd_region}.${data.aws_partition.batch_front_door.dns_suffix}"
  catalog_image_registry    = { for id in local.catalog_ids : id => try(split("/", local.catalog_image[id].uri)[0], "") }
  catalog_image_repository  = { for id in local.catalog_ids : id => try(regex("^[^/]+/(.+)@sha256:[0-9a-f]{64}$", local.catalog_image[id].uri)[0], "") }
  catalog_image_tag_uri     = { for id in local.catalog_ids : id => try(local.catalog_image[id].tag, null) == null ? null : "${local.catalog_image_registry[id]}/${local.catalog_image_repository[id]}:${local.catalog_image[id].tag}" }
  catalog_missing_features  = { for id in local.catalog_ids : id => [for f in local.catalog_entry[id].requires_features : f if !contains(try(local.catalog_image[id].features, []), f)] }
  catalog_deployed_contract = { for id in local.catalog_ids : id => try(local.catalog_image[id].contract, "none") }
  # The run contract is used only when the entry is written for it and the locked image carries it; otherwise the
  # entry runs in legacy mode (no records), which entries that require the contract never do.
  catalog_contract = {
    for id in local.catalog_ids : id => local.catalog_entry[id].intended_contract == "v1" && local.catalog_deployed_contract[id] == "v1" ? "v1" : "none"
  }

  # --- State per entry: common, then Batch ---

  catalog_state = {
    for id in local.catalog_ids : id => (
      !contains(local.catalog_enabled_ids, id) ? "off" :
      local.catalog_image[id] == null ? "needs-image" :
      length(local.catalog_missing_features[id]) > 0 ? "needs-change" :
      length(local.catalog_missing_values[id]) > 0 ? "needs-adoption-value" :
      "ok"
    )
  }

  # Fit checks against the component's instance type (EC2's own description).
  catalog_fit_instance_types = var.catalog_skip_fit_checks ? [] : sort(distinct(compact([for k in local.bfd_component_keys : local.bfd_components[k].instance_type])))
  catalog_instance = {
    for t in local.catalog_fit_instance_types : t => {
      vcpus          = try(data.aws_ec2_instance_type.catalog[t].default_vcpus, 0)
      memory_mib     = try(data.aws_ec2_instance_type.catalog[t].memory_size, 0)
      gpus           = try(sum(concat([0], [for g in data.aws_ec2_instance_type.catalog[t].gpus : g.count])), 0)
      gpu_memory_mib = try(min([for g in data.aws_ec2_instance_type.catalog[t].gpus : g.memory_size]...), 0)
      gpu_names      = try(sort([for g in data.aws_ec2_instance_type.catalog[t].gpus : "${g.manufacturer} ${g.name}"]), [])
      # Isaac Sim renders with RT cores: NVIDIA T4, A10G, L4, L40S and the RTX families, judged by the GPU name.
      rt_cores = try(length(data.aws_ec2_instance_type.catalog[t].gpus) > 0 && alltrue([
        for g in data.aws_ec2_instance_type.catalog[t].gpus :
        upper(g.manufacturer) == "NVIDIA" && can(regex("(?i)^(t4g?|a10g?|l4|l40s?)$|rtx", g.name))
      ]), false)
      x86_64 = try(contains(data.aws_ec2_instance_type.catalog[t].supported_architectures, "x86_64"), false)
    }
  }
  catalog_entry_instance_type = {
    for id in local.catalog_ids : id => try(local.bfd_components[local.catalog_entry[id].batch_component].instance_type, null)
  }
  catalog_fit_problems = {
    for id in local.catalog_ids : id => (
      var.catalog_skip_fit_checks || local.catalog_entry[id].batch_component == "" || !contains(local.bfd_component_keys, local.catalog_entry[id].batch_component) ? [] :
      local.catalog_entry_instance_type[id] == null ? ["the instance type of component ${local.catalog_entry[id].batch_component} is unknown (set instance_type in batch_front_door_queues)"] :
      compact([
        local.catalog_entry[id].vcpus <= local.catalog_instance[local.catalog_entry_instance_type[id]].vcpus ? "" :
        "${local.catalog_entry[id].vcpus} vCPUs, ${local.catalog_entry_instance_type[id]} has ${local.catalog_instance[local.catalog_entry_instance_type[id]].vcpus}",
        local.catalog_entry[id].memory_mib <= floor(local.catalog_instance[local.catalog_entry_instance_type[id]].memory_mib * (100 - var.catalog_memory_reserve_percent) / 100) ? "" :
        "${local.catalog_entry[id].memory_mib} MiB of memory, ${local.catalog_entry_instance_type[id]} offers ${floor(local.catalog_instance[local.catalog_entry_instance_type[id]].memory_mib * (100 - var.catalog_memory_reserve_percent) / 100)}",
        local.catalog_entry[id].gpus <= local.catalog_instance[local.catalog_entry_instance_type[id]].gpus ? "" :
        "${local.catalog_entry[id].gpus} GPUs, ${local.catalog_entry_instance_type[id]} has ${local.catalog_instance[local.catalog_entry_instance_type[id]].gpus}",
        local.catalog_entry[id].gpu_memory_min_gib * 1024 <= local.catalog_instance[local.catalog_entry_instance_type[id]].gpu_memory_mib ? "" :
        "${local.catalog_entry[id].gpu_memory_min_gib} GiB per GPU, ${local.catalog_entry_instance_type[id]} has ${local.catalog_instance[local.catalog_entry_instance_type[id]].gpu_memory_mib} MiB",
        !local.catalog_entry[id].rt_cores || local.catalog_instance[local.catalog_entry_instance_type[id]].rt_cores ? "" :
        "a GPU with RT cores, ${local.catalog_entry_instance_type[id]} has ${join(", ", local.catalog_instance[local.catalog_entry_instance_type[id]].gpu_names)}",
        local.catalog_instance[local.catalog_entry_instance_type[id]].x86_64 ? "" :
        "x86_64 (catalog images are linux/amd64), ${local.catalog_entry_instance_type[id]} is not",
      ])
    )
  }

  catalog_batch_state = {
    for id in local.catalog_ids : id => (
      local.catalog_state[id] != "ok" ? local.catalog_state[id] :
      local.catalog_entry[id].batch_component == "" ? "none" :
      local.catalog_entry[id].requires_contract && local.catalog_contract[id] != "v1" ? "needs-contract" :
      !contains(local.bfd_component_keys, local.catalog_entry[id].batch_component) ? "no-component" :
      length(local.catalog_fit_problems[id]) > 0 ? "does-not-fit" :
      "deployed"
    )
  }
  catalog_batch_ids = [for id in local.catalog_ids : id if local.catalog_batch_state[id] == "deployed"]

  # One line per enabled entry that is not deployed, with what to do.
  catalog_detail = {
    for id in local.catalog_ids : id => (
      local.catalog_batch_state[id] == "needs-image" ? "lock image ${local.catalog_entry[id].image_key}: pai edh admin catalog images --write-lock" :
      local.catalog_batch_state[id] == "needs-change" ? "the locked image ${local.catalog_entry[id].image_key} lacks ${join(", ", local.catalog_missing_features[id])}" :
      local.catalog_batch_state[id] == "needs-adoption-value" ? "set ${join(", ", local.catalog_missing_values[id])}" :
      local.catalog_batch_state[id] == "needs-contract" ? "the locked image ${local.catalog_entry[id].image_key} has no run contract: pai edh admin catalog images --build --write-lock" :
      local.catalog_batch_state[id] == "no-component" ? "component ${local.catalog_entry[id].batch_component} has no front-door queue: deploy it with enable_batch = true, or check batch_front_door_components" :
      local.catalog_batch_state[id] == "does-not-fit" ? "needs ${join("; ", local.catalog_fit_problems[id])}" :
      ""
    )
  }
  # Batch reasons only matter with the front door on; the common ones always do.
  catalog_skipped = [
    for id in local.catalog_enabled_ids : "${id}: ${local.catalog_batch_state[id]} (${local.catalog_detail[id]})"
    if contains(["needs-image", "needs-change", "needs-adoption-value"], local.catalog_batch_state[id]) ||
    (local.bfd_enabled && contains(["needs-contract", "no-component", "does-not-fit"], local.catalog_batch_state[id]))
  ]

  # --- The run contract (PAI_RUN_CONTRACT) ---

  # The compiler's template with its two deploy-time values filled in: the records URI and the outputs bucket.
  catalog_run_contract = {
    for id in local.catalog_ids : id => try(jsonencode(merge(local.catalog_c[id].derived.contract, {
      records = local.catalog_records_uri
      outputs = merge(local.catalog_c[id].derived.contract.outputs, { bucket = local.catalog_outputs_bucket })
    })), "")
  }
}

# Instance descriptions for the fit checks (read only).
data "aws_ec2_instance_type" "catalog" {
  for_each = toset(local.catalog_fit_instance_types)

  instance_type = each.value
}

# Holder of the catalog's preconditions: they stop the plan with a message that names what is wrong.
resource "terraform_data" "catalog_lock" {
  count = local.catalog_active ? 1 : 0

  input = try(tostring(local.catalog_lock.catalog_digest), "no lock")

  lifecycle {
    precondition {
      condition     = var.catalog_lock_path == null || local.catalog_lock_found
      error_message = "catalog_lock_path ${coalesce(var.catalog_lock_path, "-")} does not exist."
    }
    precondition {
      condition     = local.catalog_lock_schema_ok
      error_message = "${local.catalog_lock_path} is not a catalog lock (schema pai.edh/job-catalog-lock-v1). Compile it with `pai edh catalog compile`."
    }
    precondition {
      condition     = local.catalog_version_ok
      error_message = "The catalog lock needs pai ${try(join(".", local.catalog_lock_min_version), "?")} or later, and this checkout is ${try(join(".", local.catalog_checkout_version), "?")}. Update the checkout."
    }
    precondition {
      condition     = length(local.catalog_unknown_ids) == 0
      error_message = "catalog_enabled names entries that are not in the catalog lock: ${join(", ", local.catalog_unknown_ids)}."
    }
    precondition {
      condition     = length([for id in local.catalog_digest_mismatch : id if contains(local.catalog_enabled_ids, id)]) == 0
      error_message = "The catalog lock was changed after it was compiled: the digest of ${join(", ", [for id in local.catalog_digest_mismatch : id if contains(local.catalog_enabled_ids, id)])} does not match. Edit the YAML sources and run `pai edh catalog compile` instead of editing the lock."
    }
    precondition {
      condition     = length([for id in local.catalog_underived : id if contains(local.catalog_enabled_ids, id)]) == 0
      error_message = "The catalog lock lacks the compiler's derived values for ${join(", ", [for id in local.catalog_underived : id if contains(local.catalog_enabled_ids, id)])}: recompile it with this checkout's `pai edh catalog compile`."
    }
    precondition {
      condition     = length(local.catalog_partial_groups) == 0
      error_message = "Set all or none of the values of each group (the workloads refuse a partial set): ${join("; ", local.catalog_partial_groups)}."
    }
    precondition {
      condition     = length(local.catalog_bad_objects) == 0
      error_message = "These values must each name one S3 object (s3://<bucket>/<key>, no wildcard), because the job role may read exactly that object: ${join("; ", local.catalog_bad_objects)}."
    }
  }
}

# --- Warnings (never block plan or apply) ---

check "catalog_lock_present" {
  assert {
    condition     = !local.catalog_active || local.catalog_lock_found
    error_message = "No catalog lock at ${local.catalog_lock_path}, so no catalog entry is deployed. Compile it with `pai edh catalog compile`, or set catalog_lock_path."
  }
}

check "catalog_entries_deployed" {
  assert {
    condition     = length(local.catalog_skipped) == 0
    error_message = "Enabled catalog entries that are not deployed: ${join("; ", local.catalog_skipped)}."
  }
}

check "catalog_hints" {
  assert {
    condition     = length(local.catalog_warn_unless_unmet) == 0
    error_message = join(" ", local.catalog_warn_unless_unmet)
  }
}

check "catalog_input_defaults" {
  assert {
    condition     = length(flatten([for id in local.catalog_enabled_ids : local.catalog_input_unresolved[id]])) == 0
    error_message = "Input defaults that are not set, so those inputs must be given per run: ${join("; ", [for id in local.catalog_enabled_ids : "${id}: ${join(", ", local.catalog_input_unresolved[id])}" if length(local.catalog_input_unresolved[id]) > 0])}. Set the named catalog_adoption_values to give them a default."
  }
}

check "catalog_overlay_base" {
  assert {
    condition = (
      try(local.catalog_lock.base.requires_base_digest, null) == null || !fileexists(local.catalog_default_lock_path) ? true :
      try(jsondecode(file(local.catalog_default_lock_path)).catalog_digest, null) == local.catalog_lock.base.requires_base_digest
    )
    error_message = "The team lock was compiled against another version of the built-in catalog than this checkout's. Recompile it (pai edh catalog compile --overlay <dir>)."
  }
}
