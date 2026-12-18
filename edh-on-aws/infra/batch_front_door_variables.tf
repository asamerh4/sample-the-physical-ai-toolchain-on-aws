# =============================================================================
# Inputs of the EDH Batch front door (batch_front_door.tf) and of the training-job catalog (catalog.tf,
# catalog_roles.tf, run_records.tf, catalog_outputs.tf).
#
# Shared inputs of this root that both use (declared in variables.tf): edh_cluster_id, project_name and
# environment.
# =============================================================================

# --- Batch front door ---

variable "enable_batch_front_door" {
  description = "Create the PAI-owned Batch front door: one job queue on each Batch compute environment that a PAI component publishes (/<project_name>/scheduling/batch/<component>), the job definitions of the enabled catalog entries, and the submit policy that the one-time setup attaches to EDH's controller role once (step OP-I2). PAI never attaches the policy."
  type        = bool
  default     = false
}

variable "batch_front_door_name_prefix" {
  description = "Name prefix of every front-door queue, job definition and job role, and of the submit and read policies. Default: pai-<environment>-. It must start with pai-: EDH's own controller policy already covers every edh-* Batch name, so a pai- prefix keeps these resources out of reach of every other EDH cluster in the account. At most 28 characters, so that a job role <prefix>job-<entry id> fits IAM's 64-character limit."
  type        = string
  default     = null

  validation {
    condition = var.batch_front_door_name_prefix == null ? true : (
      can(regex("^pai-([a-z0-9]+-)*$", var.batch_front_door_name_prefix)) &&
      length(var.batch_front_door_name_prefix) <= 28
    )
    error_message = "batch_front_door_name_prefix must start with \"pai-\", use lowercase letters, digits and hyphens, end with \"-\", and be at most 28 characters (for example \"pai-dev-\")."
  }
}

variable "batch_front_door_components" {
  description = "Published components that get a front-door queue: names under /<project_name>/scheduling/batch/ (isaac-lab, gr00t). null (default): every published component. Components of batch_front_door_queues always get one."
  type        = list(string)
  default     = null

  validation {
    condition     = var.batch_front_door_components == null ? true : alltrue([for c in var.batch_front_door_components : can(regex("^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$", c))])
    error_message = "batch_front_door_components entries are component names such as isaac-lab and gr00t."
  }
}

variable "batch_front_door_queue_priority" {
  description = "Priority of every front-door queue. null (default): the priority of the component's own queue, as the component publishes it, so EDH jobs never go ahead of the component's direct submissions on the shared compute environment (both queues share its max_vcpus)."
  type        = number
  default     = null

  validation {
    condition = var.batch_front_door_queue_priority == null ? true : (
      var.batch_front_door_queue_priority >= 0 && var.batch_front_door_queue_priority <= 1000 &&
      floor(var.batch_front_door_queue_priority) == var.batch_front_door_queue_priority
    )
    error_message = "batch_front_door_queue_priority must be a whole number from 0 to 1000."
  }
}

variable "batch_front_door_queues" {
  description = <<-EOT
    Explicit front-door components, for compute environments that no PAI component publishes (or to override a
    published one of the same name). Each key acts as a component: its queue is named <prefix><key>, and catalog
    entries whose backends.batch.component equals the key go there. A queue reuses existing PAI compute environments,
    given by ARN in order of preference (one to three), and never one that EDH owns. Optional per key (for a
    published component, the published value applies when unset):
      priority           queue priority (default: the published one, else 1)
      instance_type      the compute environment's instance type, for the catalog's fit checks and the
                         pai:instance-type tag the CLI prices; without it, no entry is deployed there
      gpus_per_instance  informational
      ecr_repositories   the repositories the compute environment's instance role can pull (<project>/<name>);
                         an entry whose image is in another repository is refused at plan time
    Example:
      batch_front_door_queues = {
        isaac-lab = {
          compute_environment_arns = ["arn:aws:batch:<region>:111122223333:compute-environment/physical-ai-dev-rl-compute"]
          instance_type            = "<instance type>"
          ecr_repositories         = ["physical-ai/isaac-lab"]
        }
      }
  EOT
  type = map(object({
    compute_environment_arns = list(string)
    priority                 = optional(number)
    instance_type            = optional(string)
    gpus_per_instance        = optional(number)
    ecr_repositories         = optional(list(string))
  }))
  default = {}

  validation {
    condition     = alltrue([for k in keys(var.batch_front_door_queues) : can(regex("^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$", k))])
    error_message = "Queue keys use lowercase letters, digits and inner hyphens, at most 32 characters (for example \"isaac-lab\")."
  }

  validation {
    condition     = alltrue([for q in values(var.batch_front_door_queues) : length(q.compute_environment_arns) >= 1 && length(q.compute_environment_arns) <= 3])
    error_message = "Each front-door queue needs one to three compute environment ARNs (the AWS Batch limit per queue)."
  }

  validation {
    condition = alltrue(flatten([
      for q in values(var.batch_front_door_queues) : [
        for arn in q.compute_environment_arns :
        can(regex("^arn:aws[a-z-]*:batch:[a-z0-9-]+:[0-9]{12}:compute-environment/[A-Za-z0-9_-]{1,128}$", arn))
      ]
    ]))
    error_message = "compute_environment_arns must be AWS Batch compute environment ARNs (arn:aws:batch:<region>:<account-id>:compute-environment/<name>)."
  }

  validation {
    condition = alltrue(flatten([
      for q in values(var.batch_front_door_queues) : [
        for arn in q.compute_environment_arns : !can(regex(":compute-environment/edh-", arn))
      ]
    ]))
    error_message = "A front-door queue must reuse PAI compute environments only. Names starting with edh- belong to EDH."
  }

  validation {
    condition = alltrue([
      for q in values(var.batch_front_door_queues) :
      q.priority == null ? true : (q.priority >= 0 && q.priority <= 1000 && floor(q.priority) == q.priority)
    ])
    error_message = "Queue priority must be a whole number from 0 to 1000."
  }

  validation {
    condition = alltrue([
      for q in values(var.batch_front_door_queues) :
      q.instance_type == null ? true : can(regex("^[a-z0-9-]+\\.[a-z0-9]+$", q.instance_type))
    ])
    error_message = "instance_type must be an EC2 instance type such as g6e.4xlarge."
  }

  validation {
    condition = alltrue(flatten([
      for q in values(var.batch_front_door_queues) : [
        for r in(q.ecr_repositories == null ? [] : q.ecr_repositories) :
        can(regex("^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$", r))
      ]
    ]))
    error_message = "ecr_repositories entries are ECR repository names such as physical-ai/isaac-lab (no registry host, no tag)."
  }
}

variable "batch_front_door_unschedulable_cancel_seconds" {
  description = "Seconds after which a front-door queue cancels a job that AWS Batch reports as unplaceable (RUNNABLE with MISCONFIGURATION:JOB_RESOURCE_REQUIREMENT or MISCONFIGURATION:COMPUTE_ENVIRONMENT_MAX_RESOURCE, for example vCPU or memory overrides above the instance). Without it, such a job would block the queue for every later job. Waits for capacity are never cancelled."
  type        = number
  default     = 600

  validation {
    condition = (
      var.batch_front_door_unschedulable_cancel_seconds >= 600 && var.batch_front_door_unschedulable_cancel_seconds <= 86400 &&
      floor(var.batch_front_door_unschedulable_cancel_seconds) == var.batch_front_door_unschedulable_cancel_seconds
    )
    error_message = "batch_front_door_unschedulable_cancel_seconds must be a whole number from 600 to 86400 (the AWS Batch limits)."
  }
}

variable "batch_front_door_log_retention_days" {
  description = "Retention of the front-door log group that the catalog jobs write to."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.batch_front_door_log_retention_days)
    error_message = "batch_front_door_log_retention_days must be a CloudWatch Logs retention value (1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, ...)."
  }
}

variable "batch_allowed_users" {
  description = "Only for an EDH cluster that also serves non-PAI users: the EDH directory users who may use the EDH Batch pages and API, rendered into the AllowedUsers feature-flag overlay of step OP-C5, which then needs an EDH administrator for every later onboarding. Keep it empty on a PAI-dedicated cluster (the recommended setup): IAM (tagged pai- resources only), the compute environments' max_vcpus, the definitions' timeouts and the budgets limit what EDH users can run."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for u in var.batch_allowed_users : can(regex("^[a-z0-9][a-z0-9_.-]{0,31}$", u))])
    error_message = "batch_allowed_users entries must be EDH user names: lowercase letters, digits, '.', '_' and '-', starting with a letter or digit, at most 32 characters."
  }
}

# --- Training-job catalog ---

variable "enable_job_catalog" {
  description = "Publish the training-job catalog (the run-records bucket, the unattached run-records read policy and the /<project_name>/edh/job-catalog parameters) without the Batch front door, for example for an EKS front door alone. The Batch front door turns it on by itself."
  type        = bool
  default     = false
}

variable "catalog_lock_path" {
  description = "Catalog lock to deploy (schema pai.edh/job-catalog-lock-v1), for example a team's lock compiled with `pai edh catalog compile --overlay`. Absolute, or relative to the directory Terraform runs in. null (default): edh-on-aws/catalog/catalog.lock.json of this checkout."
  type        = string
  default     = null
}

variable "catalog_images" {
  description = <<-EOT
    The image lock: catalog image key => the locked image, written by `pai edh admin catalog images --write-lock`
    into catalog-images.auto.tfvars.json next to this root (adopter-specific; Git ignores it). Every uri is pinned by
    digest and in this account and Region. contract and features come from the image labels (ai.pai.run-contract,
    ai.pai.feature.<name>), never from the catalog. An image key without an entry here leaves every catalog entry
    that uses it undeployed (reason needs-image).
  EOT
  type = map(object({
    uri         = string
    tag         = optional(string)
    base_uri    = optional(string)
    base_tag    = optional(string)
    contract    = optional(string, "none")
    features    = optional(list(string), [])
    platform    = optional(string, "linux/amd64")
    resolved_at = optional(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for i in values(var.catalog_images) :
      can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.[a-z0-9.-]+/[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*@sha256:[0-9a-f]{64}$", i.uri))
    ])
    error_message = "Every catalog image uri must be an ECR image pinned by digest: <account-id>.dkr.ecr.<region>.<dns suffix>/<repository>@sha256:<64 hex digits>. Tags can be re-pushed and are refused."
  }

  validation {
    condition     = alltrue([for i in values(var.catalog_images) : contains(["v1", "none"], i.contract) && i.platform == "linux/amd64"])
    error_message = "catalog_images: contract must be \"v1\" or \"none\", and platform \"linux/amd64\" (every catalog image runs on x86_64)."
  }

  validation {
    condition     = alltrue(flatten([for i in values(var.catalog_images) : [for f in i.features : can(regex("^[a-z0-9][a-z0-9.-]{0,40}=[A-Za-z0-9._-]{1,20}$", f))]]))
    error_message = "catalog_images: features are image labels in the form <name>=<value> (ai.pai.feature.<name>)."
  }

  validation {
    condition = alltrue([
      for i in values(var.catalog_images) :
      i.tag == null ? true : (can(regex("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", i.tag)) && i.tag != "latest")
    ])
    error_message = "catalog_images: tag must be an image tag other than latest."
  }
}

variable "catalog_enabled" {
  description = "Catalog entries to deploy, by id. null (default): the entries the catalog marks enabled_by_default. Unknown ids stop the plan."
  type        = list(string)
  default     = null

  validation {
    condition     = var.catalog_enabled == null ? true : alltrue([for id in var.catalog_enabled : can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", id))])
    error_message = "catalog_enabled entries are catalog entry ids (lowercase letters, digits and hyphens, 3 to 32 characters)."
  }
}

variable "catalog_adoption_values" {
  description = <<-EOT
    Values that only the adopter can supply, used where the catalog says {adoption.<name>}: staged model archives
    and their SHA-256, a default dataset, Cosmos inputs and weights. Examples of names: gr00t_n17_dataset,
    gr00t_n17_base_model_archive, gr00t_n17_base_model_sha256, cosmos_reason2_archive, cosmos_reason2_sha256.
    Never a secret or a credential: the values land in job definitions, which every EDH user of the cluster can read.
    A catalog entry that needs a value that is not set is not deployed (reason needs-adoption-value), and a check
    names the value.
  EOT
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k in keys(var.catalog_adoption_values) : can(regex("^[a-z][a-z0-9_]{0,63}$", k))])
    error_message = "catalog_adoption_values names use lowercase letters, digits and underscores, starting with a letter (at most 64 characters)."
  }

  validation {
    condition = alltrue([
      for v in values(var.catalog_adoption_values) :
      length(v) <= 1024 && !can(regex("(-----BEGIN|(?i:aws_secret_access_key)|\\bA[KS]IA[0-9A-Z]{16}\\b|\\bhf_[A-Za-z0-9]{20,}|\\bedh_[A-Za-z0-9_-]{16,}|\\bgh[pousr]_[A-Za-z0-9]{20,})", v))
    ])
    error_message = "catalog_adoption_values must not hold secrets, keys or tokens (and at most 1024 characters each): they are visible in the job definitions. Reference secrets through catalog_secrets instead."
  }
}

variable "catalog_secrets" {
  description = "Optional secret references of catalog entries: reference name => Secrets Manager secret ARN in this account and Region (for example hf-token => the ARN of a read-only Hugging Face token). A job gets only the ARN, in a *_SECRET_ID variable, and reads the value at run time under its own role, which may read exactly that secret. Default: none."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k, v in var.catalog_secrets : can(regex("^[a-z0-9-]{1,40}$", k)) && can(regex("^arn:aws[a-z-]*:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+$", v))])
    error_message = "catalog_secrets maps reference names (lowercase letters, digits and hyphens) to Secrets Manager secret ARNs."
  }
}

variable "catalog_s3_scopes" {
  description = "Named S3 read scopes for the catalog entries' inputs, merged over the scopes of the lock: name => {bucket (default: the scope's bucket in the lock), prefix (empty, or ending with \"/\")}. A job role may read only its inputs' scopes."
  type = map(object({
    bucket = optional(string)
    prefix = string
  }))
  default = {}

  validation {
    condition = alltrue([
      for k, s in var.catalog_s3_scopes :
      can(regex("^[a-z][a-z0-9-]{0,30}[a-z0-9]$", k)) && can(regex("^([A-Za-z0-9._-]+/)*$", s.prefix)) &&
      (s.bucket == null ? true : can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", s.bucket)))
    ])
    error_message = "catalog_s3_scopes: names are slugs, buckets are S3 bucket names, prefixes are empty or end with \"/\"."
  }
}

variable "catalog_buckets" {
  description = "Buckets of the catalog jobs. Default: the Foundation's /<project_name>/checkpoints-bucket (outputs, edh-runs/<entry>/<run id>/), /<project_name>/datasets-bucket and /<project_name>/models-bucket (kept outputs). Set them where the Foundation does not publish them, for example in accounts deployed with the CDK."
  type = object({
    checkpoints = optional(string)
    datasets    = optional(string)
    models      = optional(string)
  })
  default = {}

  validation {
    condition     = alltrue([for b in compact([var.catalog_buckets.checkpoints, var.catalog_buckets.datasets, var.catalog_buckets.models]) : can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", b))])
    error_message = "catalog_buckets must be S3 bucket names."
  }
}

variable "catalog_kms_key_arns" {
  description = "Customer-managed KMS keys of the buckets and secrets that the catalog jobs use (none with the default SSE-S3 encryption). The job roles may use them only through S3 and Secrets Manager in this Region."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for k in var.catalog_kms_key_arns : can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", k))])
    error_message = "catalog_kms_key_arns must be KMS key ARNs (arn:aws:kms:<region>:<account-id>:key/<key-id>)."
  }
}

variable "catalog_records_kms_key_arn" {
  description = "Customer-managed KMS key for the run-records bucket. null (default): SSE-S3."
  type        = string
  default     = null

  validation {
    condition     = var.catalog_records_kms_key_arn == null ? true : can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$", var.catalog_records_kms_key_arn))
    error_message = "catalog_records_kms_key_arn must be a KMS key ARN."
  }
}

variable "catalog_run_log_retention_days" {
  description = "Days after which the redacted run logs in the run-records bucket (v1/logs/) expire. Run records, status and the index never expire."
  type        = number
  default     = 90

  validation {
    condition     = var.catalog_run_log_retention_days >= 1 && var.catalog_run_log_retention_days <= 3653 && floor(var.catalog_run_log_retention_days) == var.catalog_run_log_retention_days
    error_message = "catalog_run_log_retention_days must be a whole number from 1 to 3653."
  }
}

variable "catalog_records_verify_owner" {
  description = "Let the job roles call batch:DescribeJobs, so a run's record names the EDH user that EDH tagged on the job (edh:JobOwner) instead of the user the request claims. The action has no resource-level permission: code in a job can then describe any Batch job of the account whose id it knows."
  type        = bool
  default     = true
}

variable "catalog_memory_reserve_percent" {
  description = "Share of an instance's memory that a job definition may not request (left to the container agent and the operating system), used by the fit checks."
  type        = number
  default     = 6

  validation {
    condition     = var.catalog_memory_reserve_percent >= 0 && var.catalog_memory_reserve_percent <= 50
    error_message = "catalog_memory_reserve_percent must be between 0 and 50."
  }
}

variable "catalog_skip_fit_checks" {
  description = "Deploy catalog entries without checking their vCPU, memory, GPU, GPU-memory, RT-core and x86_64 needs against the component's instance type: an escape hatch for instance families whose EC2 description is incomplete. A job that does not fit stays unplaceable, and its queue cancels it."
  type        = bool
  default     = false
}
