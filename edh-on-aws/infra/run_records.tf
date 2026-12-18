# =============================================================================
# The run-records bucket and its read policy (with the job catalog: the Batch front door or enable_job_catalog).
#
# The run wrapper in each catalog image (pai-run) writes, for every run on every launch path (CLI, portal,
# pipeline): v1/runs/<entry>/<run id>/ (run.json with a conditional put, status.json, heartbeat.json),
# v1/logs/<entry>/<run id>/ (redacted log parts, which expire) and v1/index/<yyyy-mm>/<entry>/<run id>.json. The
# records are display data: they never decide who may do what.
#
#   * Block Public Access (all four settings), ACLs off (BucketOwnerEnforced), SSE-S3 or the customer-managed key of
#     catalog_records_kms_key_arn, no versioning (run.json is protected by the conditional put; status and index
#     objects are rewritten by design);
#   * the bucket policy only denies: requests without TLS, and record writes by any principal other than the
#     catalog job roles (<prefix>job-*) and an EKS front door's job role (<prefix>edh-eks-<cluster>-job). The
#     component compute environments' instance roles may write every <project>-<env>-* bucket, and code in a job
#     can reach them, so without this deny such code could rewrite any record. There is no Allow statement: access
#     comes from identity policies only;
#   * runs_read: an UNATTACHED read policy for the records and the run outputs (edh-runs/ in the checkpoints and
#     models buckets). The one-time setup may attach it to EDH's desktop role, for desktops without IAM Identity
#     Center; the account administrator adds the same statements to the engineers' permission set.
#
# force_destroy is off: the teardown empties the bucket explicitly, after the user confirms.
# =============================================================================

locals {
  catalog_records_arn = "arn:${local.bfd_partition}:s3:::${local.catalog_records_bucket}"

  # The principals that may write records: the catalog job roles of this root and the job role of an EKS front door
  # of the same prefix. aws:PrincipalArn of a role session is the role's ARN, path included.
  catalog_records_writers = [
    "arn:${local.bfd_partition}:iam::${local.bfd_account}:role${local.catalog_role_path}${local.bfd_prefix}job-*",
    "arn:${local.bfd_partition}:iam::${local.bfd_account}:role/*${local.bfd_prefix}edh-eks-*-job",
  ]

  catalog_records_bucket_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.catalog_records_arn, "${local.catalog_records_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "DenyRecordWritesByOtherPrincipals"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.catalog_records_arn}/v1/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.catalog_records_writers } }
      },
    ]
  })

  catalog_tags = {
    Project         = var.project_name
    Environment     = var.environment
    Component       = "edh-job-catalog"
    "pai:protected" = "true"
  }

  # --- The read policy (unattached) ---

  runs_read_policy_name = "${local.bfd_prefix}edh-runs-read"
  runs_read_policy_path = "/${var.project_name}/"
  # Known at plan time, so the one-time setup can show the exact ARN before the policy exists.
  runs_read_policy_arn = "arn:${local.bfd_partition}:iam::${local.bfd_account}:policy${local.runs_read_policy_path}${local.runs_read_policy_name}"

  catalog_output_buckets = compact([local.catalog_outputs_bucket, local.catalog_models_bucket])
  catalog_read_key_arns  = compact(concat(var.catalog_kms_key_arns, [var.catalog_records_kms_key_arn]))

  runs_read_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid       = "ListRunRecords"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = local.catalog_records_arn
          Condition = { StringLike = { "s3:prefix" = ["v1/*"] } }
        },
      ],
      length(local.catalog_output_buckets) == 0 ? [] : [
        {
          Sid       = "ListRunOutputs"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = [for b in local.catalog_output_buckets : "arn:${local.bfd_partition}:s3:::${b}"]
          Condition = { StringLike = { "s3:prefix" = ["edh-runs/*"] } }
        },
      ],
      [
        {
          Sid      = "ReadRunRecordsAndOutputs"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = concat(["${local.catalog_records_arn}/v1/*"], [for b in local.catalog_output_buckets : "arn:${local.bfd_partition}:s3:::${b}/edh-runs/*"])
        },
      ],
      length(local.catalog_read_key_arns) == 0 ? [] : [
        {
          Sid       = "DecryptRunRecordsAndOutputs"
          Effect    = "Allow"
          Action    = "kms:Decrypt"
          Resource  = local.catalog_read_key_arns
          Condition = { StringEquals = { "kms:ViaService" = "s3.${local.bfd_region}.${data.aws_partition.batch_front_door.dns_suffix}" } }
        },
      ],
    )
  })
}

resource "aws_s3_bucket" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket        = local.catalog_records_bucket
  force_destroy = false
  tags          = merge(local.catalog_tags, { Name = local.catalog_records_bucket })

  lifecycle {
    precondition {
      condition     = length(local.catalog_records_bucket) <= 63
      error_message = "The run-records bucket name ${local.catalog_records_bucket} is longer than S3's 63 characters: shorten project_name or environment."
    }
  }
}

resource "aws_s3_bucket_public_access_block" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket                  = aws_s3_bucket.run_records[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket = aws_s3_bucket.run_records[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket = aws_s3_bucket.run_records[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = var.catalog_records_kms_key_arn == null ? "AES256" : "aws:kms"
      kms_master_key_id = var.catalog_records_kms_key_arn
    }
    bucket_key_enabled = var.catalog_records_kms_key_arn != null
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket = aws_s3_bucket.run_records[0].id

  rule {
    id     = "expire-run-logs"
    status = "Enabled"
    filter {
      prefix = "v1/logs/"
    }
    expiration {
      days = var.catalog_run_log_retention_days
    }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_s3_bucket_policy" "run_records" {
  count = local.catalog_active ? 1 : 0

  bucket = aws_s3_bucket.run_records[0].id
  policy = local.catalog_records_bucket_policy

  # The policy is written after Block Public Access, which it must never weaken.
  depends_on = [aws_s3_bucket_public_access_block.run_records]
}

resource "aws_iam_policy" "runs_read" {
  count = local.catalog_active ? 1 : 0

  name        = local.runs_read_policy_name
  path        = local.runs_read_policy_path
  description = "Read the PAI run records and run outputs (edh-runs/). Unattached: the one-time setup may attach it to EDH's desktop role; never attached by PAI."
  policy      = local.runs_read_policy_json
  tags        = local.catalog_tags
}
