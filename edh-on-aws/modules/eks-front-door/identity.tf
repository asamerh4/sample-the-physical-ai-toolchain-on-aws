# AWS identity of EDH job pods: one IAM role, assumed through EKS Pod Identity by the service account pai-edh-job
# in the job namespace of this cluster only. Every EDH user of the namespace shares it, as with a Batch job role,
# and a user runs their code under it; that is acceptable on a PAI-dedicated EDH cluster only.
#
# Rights: read the configured input prefixes; read and write only under each profile's output prefix
# (<outputs.prefix><profile>/); with the catalog's records bucket, write each profile's own run records and read
# its run.json (the run wrapper's conflict check against a reused Job name, and the first start that its deadline
# counts from); customer managed keys only through S3. No delete, no Secrets Manager, no ECR (the nodes pull the
# images).

locals {
  write_prefixes = module.job_shape.write_prefixes
  read_buckets   = sort(distinct([for r in var.s3_read_prefixes : r.bucket]))
  records_arn    = var.records == null ? null : "arn:${local.partition}:s3:::${var.records.bucket}"
  kms_keys       = sort(distinct(concat(var.kms_key_arns, compact([try(var.records.kms_key_arn, null)]))))

  # flatten keeps statements of different shapes (with and without a Condition) in one list.
  job_policy_statements = flatten([
    length(var.s3_read_prefixes) == 0 ? [] : [{
      Sid      = "ReadInputs"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = sort(distinct([for r in var.s3_read_prefixes : "arn:${local.partition}:s3:::${r.bucket}/${r.prefix}*"]))
    }],
    [for i, b in local.read_buckets : {
      Sid       = "ListInputs${i}"
      Effect    = "Allow"
      Action    = ["s3:ListBucket"]
      Resource  = ["arn:${local.partition}:s3:::${b}"]
      Condition = { StringLike = { "s3:prefix" = sort(distinct([for r in var.s3_read_prefixes : "${r.prefix}*" if r.bucket == b])) } }
    }],
    [{
      Sid      = "WriteOwnOutputs"
      Effect   = "Allow"
      Action   = ["s3:AbortMultipartUpload", "s3:GetObject", "s3:PutObject"]
      Resource = sort([for id, prefix in local.write_prefixes : "arn:${local.partition}:s3:::${var.outputs.bucket}/${prefix}*"])
      }, {
      Sid       = "ListOwnOutputs"
      Effect    = "Allow"
      Action    = ["s3:ListBucket"]
      Resource  = ["arn:${local.partition}:s3:::${var.outputs.bucket}"]
      Condition = { StringLike = { "s3:prefix" = sort([for id, prefix in local.write_prefixes : "${prefix}*"]) } }
    }],
    local.records_arn == null ? [] : [{
      # The run wrapper's records of each profile (catalog entry): run.json with a conditional put, status, heartbeat,
      # log parts and the month index. The same shape as a catalog entry's Batch role (modules/catalog-iam).
      Sid    = "WriteOwnRunRecords"
      Effect = "Allow"
      Action = ["s3:PutObject"]
      Resource = sort(flatten([for id in keys(var.profiles) : [
        "${local.records_arn}/v1/runs/${id}/*", "${local.records_arn}/v1/logs/${id}/*", "${local.records_arn}/v1/index/*/${id}/*",
      ]]))
      }, {
      Sid      = "ReadOwnRunRecords"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = sort([for id in keys(var.profiles) : "${local.records_arn}/v1/runs/${id}/*"])
    }],
    length(local.kms_keys) == 0 ? [] : [{
      Sid       = "UseBucketKeysThroughS3"
      Effect    = "Allow"
      Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
      Resource  = local.kms_keys
      Condition = { StringEquals = { "kms:ViaService" = "s3.${local.region}.${local.dns_suffix}" } }
    }],
  ])

  job_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = local.job_policy_statements
  })
}

resource "aws_iam_role" "job" {
  name = local.job_role_name
  path = "/${var.project_name}/"

  # EKS Pod Identity, for this cluster only (confused-deputy protection through the source account and cluster).
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "EksPodIdentityForEdhJobs"
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnEquals    = { "aws:SourceArn" = local.cluster.arn }
      }
    }]
  })

  tags = local.tags

  depends_on = [terraform_data.contract]
}

resource "aws_iam_role_policy" "job" {
  name   = "edh-jobs-s3"
  role   = aws_iam_role.job.id
  policy = local.job_policy

  lifecycle {
    precondition {
      condition     = length(local.job_policy) <= 10240
      error_message = "The job role's policy has ${length(local.job_policy)} characters, above IAM's 10,240 for a role's inline policies: serve fewer profiles or read prefixes on this cluster."
    }
  }
}

resource "aws_eks_pod_identity_association" "job" {
  cluster_name    = var.cluster_name
  namespace       = kubernetes_namespace_v1.jobs.metadata[0].name
  service_account = kubernetes_service_account_v1.job.metadata[0].name
  role_arn        = aws_iam_role.job.arn
  tags            = local.tags
}
