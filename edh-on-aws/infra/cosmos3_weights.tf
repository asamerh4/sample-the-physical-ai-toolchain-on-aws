# =============================================================================
# Cosmos 3 Nano weights bundle: an opt-in AWS CodeBuild project that stages the offline bundle once.
#
# The catalog entry cosmos3-nano-generate never downloads from Hugging Face: its jobs restore one tar from S3 and
# check its SHA-256 (adoption values cosmos3_nano_archive and cosmos3_nano_sha256). With
# cosmos3_weights_build = true this root creates the build that makes that tar:
# ../catalog/images/cosmos3-job/stage_weights.py downloads the pinned Nano and guardrail revisions with the Hugging
# Face token of catalog_secrets["hf-token"], packs a reproducible tar, uploads it with its SHA-256 under
# s3://<datasets bucket>/cosmos3-assets/archives/ and prints both adoption values.
#
# The build needs no GPU and no network inside the VPC. Its role may read exactly that one secret, write objects
# under that one prefix (no delete, no listing) and write its own log group: nothing else. Starting it needs
# codebuild:StartBuild, so only your AWS administrators can run it; EDH users cannot.
# =============================================================================

variable "cosmos3_weights_build" {
  description = "Create the AWS CodeBuild project that stages the Cosmos 3 Nano weights bundle once (needs catalog_secrets[\"hf-token\"] and the Foundation's datasets bucket). Default: off."
  type        = bool
  default     = false
}

locals {
  cosmos3_weights_on      = var.cosmos3_weights_build
  cosmos3_weights_name    = "${local.prefix}-cosmos3-weights"
  cosmos3_weights_secret  = lookup(var.catalog_secrets, "hf-token", null)
  cosmos3_weights_bucket  = local.catalog_datasets_bucket
  cosmos3_weights_prefix  = "cosmos3-assets/archives/"
  cosmos3_weights_project = "arn:${local.partition}:codebuild:${var.aws_region}:${local.account_id}:project/${local.cosmos3_weights_name}"
  cosmos3_weights_logs    = "/aws/codebuild/${local.cosmos3_weights_name}"
  cosmos3_weights_log_arn = "arn:${local.partition}:logs:${var.aws_region}:${local.account_id}:log-group:${local.cosmos3_weights_logs}"
  cosmos3_weights_files   = "${path.module}/../catalog/images/cosmos3-job"
}

resource "aws_cloudwatch_log_group" "cosmos3_weights" {
  count = local.cosmos3_weights_on ? 1 : 0

  name              = local.cosmos3_weights_logs
  retention_in_days = 30
  tags              = merge(local.common_tags, local.pai_protected_tags)
}

resource "aws_iam_role" "cosmos3_weights" {
  count = local.cosmos3_weights_on ? 1 : 0

  name        = local.cosmos3_weights_name
  path        = "/${var.project_name}/"
  description = "Stages the Cosmos 3 Nano weights bundle: reads the hf-token secret, writes ${local.cosmos3_weights_prefix} of the datasets bucket."
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "codebuild.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = local.cosmos3_weights_project }
      }
    }]
  })
  tags = merge(local.common_tags, local.pai_protected_tags)

  lifecycle {
    precondition {
      condition     = local.cosmos3_weights_secret != null
      error_message = "cosmos3_weights_build needs catalog_secrets[\"hf-token\"]: the ARN of a Secrets Manager secret with a read-only Hugging Face token whose account accepted the licences of nvidia/Cosmos-1.0-Guardrail and nvidia/Cosmos-Guardrail1."
    }
    precondition {
      condition     = local.cosmos3_weights_bucket != null
      error_message = "cosmos3_weights_build needs the datasets bucket: deploy the Foundation, or set catalog_buckets.datasets."
    }
  }
}

resource "aws_iam_role_policy" "cosmos3_weights" {
  count = local.cosmos3_weights_on ? 1 : 0

  name = "stage-cosmos3-weights"
  role = aws_iam_role.cosmos3_weights[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "ReadTheHuggingFaceToken"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = local.cosmos3_weights_secret
      },
      {
        Sid      = "WriteTheBundle"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "arn:${local.partition}:s3:::${local.cosmos3_weights_bucket}/${local.cosmos3_weights_prefix}*"
      },
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${local.cosmos3_weights_log_arn}:*"
      },
      ], length(var.catalog_kms_key_arns) == 0 ? [] : [{
        Sid       = "UseTheCustomerManagedKeys"
        Effect    = "Allow"
        Action    = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource  = var.catalog_kms_key_arns
        Condition = { StringLike = { "kms:ViaService" = ["s3.${var.aws_region}.amazonaws.com", "secretsmanager.${var.aws_region}.amazonaws.com"] } }
    }])
  })
}

resource "aws_codebuild_project" "cosmos3_weights" {
  count = local.cosmos3_weights_on ? 1 : 0

  name          = local.cosmos3_weights_name
  description   = "Stages the Cosmos 3 Nano weights bundle for the catalog entry cosmos3-nano-generate (run once; prints the two adoption values)."
  service_role  = aws_iam_role.cosmos3_weights[0].arn
  build_timeout = 120

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    compute_type = "BUILD_GENERAL1_2XLARGE" # about 800 GB of local disk: the download and the tar fit side by side
    image        = "aws/codebuild/standard:7.0"
    type         = "LINUX_CONTAINER"

    environment_variable {
      name  = "HF_TOKEN_SECRET_ID"
      value = coalesce(local.cosmos3_weights_secret, "unset") # an ARN, not the secret
    }
    environment_variable {
      name  = "COSMOS3_STAGE_S3_PREFIX"
      value = "s3://${coalesce(local.cosmos3_weights_bucket, "unset")}/${trimsuffix(local.cosmos3_weights_prefix, "/")}"
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.cosmos3_weights[0].name
    }
  }

  source {
    type = "NO_SOURCE"
    buildspec = templatefile("${local.cosmos3_weights_files}/weights.buildspec.yml.tftpl", {
      stage_weights = base64gzip(file("${local.cosmos3_weights_files}/stage_weights.py"))
      versions      = base64gzip(file("${local.cosmos3_weights_files}/versions.env"))
      requirements  = base64gzip(file("${local.cosmos3_weights_files}/stage-weights.requirements.txt"))
    })
  }

  tags = merge(local.common_tags, local.pai_protected_tags)
}

output "cosmos3_weights_start_command" {
  description = "Stages the Cosmos 3 Nano weights bundle (with cosmos3_weights_build = true): about 30 to 45 minutes, then the log's COSMOS3_STAGED line names both adoption values."
  value       = local.cosmos3_weights_on ? "aws codebuild start-build --region ${var.aws_region} --project-name ${local.cosmos3_weights_name}" : null
}
