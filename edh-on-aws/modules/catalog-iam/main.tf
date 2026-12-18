# =============================================================================
# catalog-iam: least-privilege IAM statements for training-job catalog entries, compiled from what each entry
# declares in the catalog lock. Pure: locals only, no providers, no resources.
#
# edh-on-aws/infra uses it for the job role of each catalog entry on the Batch front door (mode "batch"). Mode "eks"
# (the union of several entries, never Secrets Manager or batch:DescribeJobs) is for a root that holds the lock; the
# EKS front door (modules/eks-front-door/identity.tf), which gets its profiles without the lock, gives its one job
# role the same run-record statements per profile and reads its inputs through s3_read_prefixes.
#
# An entry's role may, and nothing else:
#   * write its own outputs, s3://<outputs bucket>/edh-runs/<entry>/*, and list them;
#   * write its own run records in the records bucket (v1/runs/<entry>/*, v1/logs/<entry>/*,
#     v1/index/*/<entry>/*) and read v1/runs/<entry>/* (the run wrapper's conflict check);
#   * read what its inputs declare: the named read scopes, and the outputs of every entry of the lock that produces
#     an artifact kind the input accepts, in the outputs bucket and, for kept copies, in the models bucket (not for
#     an input that must read from the bucket the run writes to);
#   * read exactly the objects that its reads_constants resolve to (staged model archives);
#   * use the listed customer-managed KMS keys through S3 only;
#   * mode batch only: read the secrets configured for its secret references (and decrypt them through Secrets
#     Manager), and describe Batch jobs, so the run wrapper can read its own job's owner tag.
# Never: role passing, object deletion, ECR access (the compute environment's instance role pulls the images),
# wildcard actions, or a "*" resource other than for batch:DescribeJobs, which has no resource-level permission.
# =============================================================================

locals {
  s3      = "arn:${var.partition}:s3:::"
  entries = try(var.lock.entries, {})
  ids     = sort(distinct(var.entry_ids))
  models  = try(var.buckets.models, null)

  # --- Producers of each artifact kind: every entry of the lock, deployed here or not ---

  produced_kinds = {
    for id in sort(keys(local.entries)) : id => distinct([for p in try(local.entries[id].compiled.produces, []) : tostring(p.kind)])
  }
  all_kinds = sort(distinct(flatten([for id in keys(local.produced_kinds) : local.produced_kinds[id]])))
  producers_of_kind = {
    for kind in local.all_kinds : kind => sort([for id in keys(local.produced_kinds) : id if contains(local.produced_kinds[id], kind)])
  }

  # --- What each entry's inputs declare ---

  same_bucket_inputs = {
    for id in local.ids : id => [
      for r in try(local.entries[id].compiled.rules, []) : try(tostring(r.input), "") if try(r.rule, "") == "same-bucket"
    ]
  }
  inputs = {
    for id in local.ids : id => [
      for key in sort(keys(try(local.entries[id].compiled.inputs, {}))) : {
        kinds       = [for k in try(local.entries[id].compiled.inputs[key].kinds, []) : tostring(k)]
        scopes      = [for s in try(local.entries[id].compiled.inputs[key].scopes, []) : tostring(s)]
        same_bucket = contains(local.same_bucket_inputs[id], key)
      }
    ]
  }
  producers = {
    for id in local.ids : id => sort(distinct(flatten([
      for i in local.inputs[id] : [for k in i.kinds : lookup(local.producers_of_kind, k, [])]
    ])))
  }
  kept_producers = {
    for id in local.ids : id => local.models == null ? [] : sort(distinct(flatten([
      for i in local.inputs[id] : [for k in i.kinds : lookup(local.producers_of_kind, k, [])] if !i.same_bucket
    ])))
  }
  scope_reads = {
    for id in local.ids : id => [
      for name in sort(distinct(flatten([for i in local.inputs[id] : i.scopes]))) : var.scopes[name] if contains(keys(var.scopes), name)
    ]
  }
  read_objects = {
    for id in local.ids : id => sort(distinct([for o in lookup(var.reads_objects, id, []) : "${local.s3}${trimprefix(o, "s3://")}"]))
  }
  secrets = { for id in local.ids : id => var.mode == "batch" ? sort(distinct(lookup(var.secret_arns, id, []))) : [] }

  # --- Resources per entry ---

  own_outputs = { for id in local.ids : id => "${local.s3}${var.buckets.outputs}/edh-runs/${id}/*" }
  get_inputs = {
    for id in local.ids : id => sort(distinct(concat(
      [for p in local.producers[id] : "${local.s3}${var.buckets.outputs}/edh-runs/${p}/*"],
      [for p in local.kept_producers[id] : "${local.s3}${local.models}/edh-runs/${p}/*"],
      [for s in local.scope_reads[id] : "${local.s3}${s.bucket}/${s.prefix}*"],
      local.read_objects[id],
    )))
  }
  # ListBucket is granted per bucket, only for the prefixes above (s3:prefix condition).
  list_pairs = {
    for id in local.ids : id => concat(
      [{ bucket = var.buckets.outputs, prefix = "edh-runs/${id}/*" }],
      [for p in local.producers[id] : { bucket = var.buckets.outputs, prefix = "edh-runs/${p}/*" }],
      [for p in local.kept_producers[id] : { bucket = local.models, prefix = "edh-runs/${p}/*" }],
      [for s in local.scope_reads[id] : { bucket = s.bucket, prefix = "${s.prefix}*" }],
    )
  }
  records_put = {
    for id in local.ids : id => [
      "${local.s3}${var.buckets.records}/v1/runs/${id}/*",
      "${local.s3}${var.buckets.records}/v1/logs/${id}/*",
      "${local.s3}${var.buckets.records}/v1/index/*/${id}/*",
    ]
  }
  records_get = { for id in local.ids : id => ["${local.s3}${var.buckets.records}/v1/runs/${id}/*"] }

  kms_keys = sort(distinct(var.kms_key_arns))

  # --- Statements ---

  # Built from a resource set (one entry, or the union of several), so per-entry roles and the EKS union use the
  # same shapes.
  sets = merge(
    {
      for id in local.ids : "entry:${id}" => {
        own_outputs = [local.own_outputs[id]]
        get_inputs  = local.get_inputs[id]
        list_pairs  = local.list_pairs[id]
        records_put = local.records_put[id]
        records_get = local.records_get[id]
        secrets     = local.secrets[id]
      }
    },
    {
      union = {
        own_outputs = sort([for id in local.ids : local.own_outputs[id]])
        get_inputs  = sort(distinct(flatten([for id in local.ids : local.get_inputs[id]])))
        list_pairs  = flatten([for id in local.ids : local.list_pairs[id]])
        records_put = sort(flatten([for id in local.ids : local.records_put[id]]))
        records_get = sort(flatten([for id in local.ids : local.records_get[id]]))
        secrets     = sort(distinct(flatten([for id in local.ids : local.secrets[id]])))
      }
    },
  )
  set_lists = {
    for name, s in local.sets : name => {
      for b in sort(distinct([for x in s.list_pairs : x.bucket])) : b => sort(distinct([for x in s.list_pairs : x.prefix if x.bucket == b]))
    }
  }
  statements = {
    for name, s in local.sets : name => concat(
      [
        {
          Sid      = "WriteOwnOutputs"
          Effect   = "Allow"
          Action   = ["s3:PutObject", "s3:AbortMultipartUpload"]
          Resource = s.own_outputs
        },
      ],
      length(s.get_inputs) == 0 ? [] : [
        {
          Sid      = "ReadInputs"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = s.get_inputs
        },
      ],
      [
        for i, b in keys(local.set_lists[name]) : {
          Sid       = "ListBucket${i + 1}"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = "${local.s3}${b}"
          Condition = { StringLike = { "s3:prefix" = local.set_lists[name][b] } }
        }
      ],
      [
        {
          Sid      = "WriteOwnRunRecords"
          Effect   = "Allow"
          Action   = "s3:PutObject"
          Resource = s.records_put
        },
        {
          Sid      = "ReadOwnRunRecords"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = s.records_get
        },
      ],
      length(local.kms_keys) == 0 ? [] : [
        {
          Sid       = "UseBucketKeysThroughS3"
          Effect    = "Allow"
          Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
          Resource  = local.kms_keys
          Condition = { StringEquals = { "kms:ViaService" = "s3.${var.region}.${var.dns_suffix}" } }
        },
      ],
      length(s.secrets) == 0 ? [] : [
        {
          Sid      = "ReadConfiguredSecrets"
          Effect   = "Allow"
          Action   = "secretsmanager:GetSecretValue"
          Resource = s.secrets
        },
      ],
      length(s.secrets) == 0 || length(local.kms_keys) == 0 ? [] : [
        {
          Sid       = "DecryptSecretsThroughSecretsManager"
          Effect    = "Allow"
          Action    = "kms:Decrypt"
          Resource  = local.kms_keys
          Condition = { StringEquals = { "kms:ViaService" = "secretsmanager.${var.region}.${var.dns_suffix}" } }
        },
      ],
      var.mode != "batch" || !var.verify_owner ? [] : [
        {
          # The run wrapper reads its own job (AWS_BATCH_JOB_ID) for EDH's owner tag; the action has no
          # resource-level permission.
          Sid      = "ReadOwnJobTags"
          Effect   = "Allow"
          Action   = "batch:DescribeJobs"
          Resource = "*"
        },
      ],
    )
  }
}
