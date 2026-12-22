# =============================================================================
# Inputs of the catalog-iam module. The caller resolves every deploy-time value (bucket names, scopes, archive
# objects, secret ARNs); this module only turns an entry's declarations in the catalog lock into IAM statements.
# =============================================================================

variable "lock" {
  description = "The decoded training-job catalog lock (jsondecode of catalog.lock.json). The module reads entries.<id>.compiled (inputs, rules, produces) of every entry: an entry's inputs may read the outputs of every entry in the lock that produces an artifact kind they accept."
  type        = any
}

variable "entry_ids" {
  description = "The entries to compile statements for: keys of lock.entries."
  type        = list(string)

  validation {
    condition     = alltrue([for id in var.entry_ids : contains(keys(try(var.lock.entries, {})), id)])
    error_message = "Every entry_ids element must be a key of lock.entries."
  }
}

variable "mode" {
  description = "batch: one job role per entry (secrets and batch:DescribeJobs allowed). eks: the union for the one service account of an EKS job namespace (never Secrets Manager, never batch:DescribeJobs)."
  type        = string
  default     = "batch"

  validation {
    condition     = contains(["batch", "eks"], var.mode)
    error_message = "mode must be \"batch\" or \"eks\"."
  }
}

variable "partition" {
  description = "AWS partition of the ARNs (aws, aws-cn, ...)."
  type        = string
}

variable "dns_suffix" {
  description = "DNS suffix of the partition (amazonaws.com in the aws partition), for the kms:ViaService conditions."
  type        = string
  default     = "amazonaws.com"
}

variable "region" {
  description = "AWS Region of the jobs, the buckets' service endpoints and the secrets."
  type        = string
}

variable "account_id" {
  description = "AWS account of the jobs."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "buckets" {
  description = "Bucket names: outputs (the Foundation checkpoints bucket that holds edh-runs/<entry>/<run id>/), models (kept copies under edh-runs/; optional) and records (the run-records bucket)."
  type = object({
    outputs = string
    models  = optional(string)
    records = string
  })
}

variable "scopes" {
  description = "Named S3 read scopes, already resolved: name => {bucket, prefix}. A prefix is empty (the whole bucket) or ends with \"/\". Scopes whose bucket did not resolve are left out by the caller, so inputs naming them get no grant."
  type = map(object({
    bucket = string
    prefix = string
  }))
  default = {}

  validation {
    condition     = alltrue([for s in values(var.scopes) : can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", s.bucket)) && can(regex("^([A-Za-z0-9._-]+/)*$", s.prefix))])
    error_message = "scopes: each bucket must be an S3 bucket name, each prefix empty or ending with \"/\"."
  }
}

variable "reads_objects" {
  description = "Per entry, the S3 objects (s3://bucket/key) that its reads_constants resolve to, such as staged model archives. The role may read exactly these objects."
  type        = map(list(string))
  default     = {}

  validation {
    condition     = alltrue(flatten([for objects in values(var.reads_objects) : [for o in objects : can(regex("^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/[^*?]*[^*?/]$", o))]]))
    error_message = "reads_objects: each element must be one object, s3://<bucket>/<key>, without wildcards."
  }
}

variable "secret_arns" {
  description = "Per entry, the Secrets Manager secret ARNs configured for its secret references (mode batch only; ignored for eks)."
  type        = map(list(string))
  default     = {}

  validation {
    condition     = alltrue(flatten([for arns in values(var.secret_arns) : [for a in arns : can(regex("^arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+$", a))]]))
    error_message = "secret_arns: each element must be a Secrets Manager secret ARN."
  }
}

variable "kms_key_arns" {
  description = "Customer-managed KMS keys of the buckets and secrets that the jobs use. Each is usable only through S3 (and, in mode batch with secrets, through Secrets Manager) in this Region."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for k in var.kms_key_arns : can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", k))])
    error_message = "kms_key_arns must be KMS key ARNs (arn:aws:kms:<region>:<account-id>:key/<key-id>)."
  }
}

variable "verify_owner" {
  description = "Mode batch: allow batch:DescribeJobs, so the run wrapper can read its own job's owner tag (EDH sets it from the user's session). The action has no resource-level permission, so the statement uses Resource \"*\"."
  type        = bool
  default     = true
}
