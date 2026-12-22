# Inputs of the EKS front door. Every value is an adoption parameter: nothing here names an account, Region,
# cluster, network or user, and nothing has a default that belongs to one environment.

variable "cluster_name" {
  description = "Name of the PAI EKS cluster to expose to EDH (same account and Region as EDH)."
  type        = string
  validation {
    condition     = can(regex("^[0-9A-Za-z][A-Za-z0-9_-]{0,99}$", var.cluster_name))
    error_message = "cluster_name must be an EKS cluster name (letters, digits, '-' and '_', at most 100 characters)."
  }
}

variable "project_name" {
  description = "PAI project name: IAM role path /<project_name>/ and the metadata parameter /<project_name>/edh/eks/<cluster_name>."
  type        = string
  default     = "physical-ai"
  validation {
    # "edh" would put the metadata under /edh/, which belongs to EDH.
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.project_name)) && var.project_name != "edh"
    error_message = "project_name must be 2 to 31 lowercase letters, digits or '-', start with a letter, and not be \"edh\"."
  }
}

variable "environment" {
  description = "PAI environment name, used in resource names."
  type        = string
  default     = "dev"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,15}$", var.environment))
    error_message = "environment must be 1 to 16 lowercase letters, digits or '-', starting with a letter."
  }
}

variable "name_prefix" {
  description = "Prefix of IAM role names. null means \"pai-<environment>-\", as for the Batch front door."
  type        = string
  default     = null
  validation {
    condition     = var.name_prefix == null || can(regex("^[a-z][a-z0-9-]{0,26}-$", var.name_prefix))
    error_message = "name_prefix must be lowercase letters, digits and '-', end with '-', and be at most 28 characters."
  }
}

variable "edh_cluster_ids" {
  description = "EDH cluster ids whose Jobs this cluster runs (EDH writes its id into the label edh_ClusterId). Two only during an EDH blue/green overlap."
  type        = list(string)
  validation {
    condition     = length(var.edh_cluster_ids) >= 1 && length(var.edh_cluster_ids) <= 2 && alltrue([for id in var.edh_cluster_ids : can(regex("^edh-[A-Za-z0-9]{1,11}$", id))])
    error_message = "edh_cluster_ids must hold one or two EDH cluster ids of the form edh-<1 to 11 letters or digits>."
  }
}

variable "edh_controller_role_arns" {
  description = "IAM role ARNs of EDH's controllers (ControllerIAMRoleArn of each EDH cluster). Each gets an EKS access entry in the group of submitter_group, with no EKS access policy."
  type        = list(string)
  validation {
    condition     = length(var.edh_controller_role_arns) >= 1 && alltrue([for a in var.edh_controller_role_arns : can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", a))])
    error_message = "edh_controller_role_arns must hold IAM role ARNs."
  }
}

variable "namespace" {
  description = "The one namespace EDH's Jobs run in. EDH's portal default \"default\" is never used."
  type        = string
  default     = "edh-jobs"
  validation {
    condition = (
      can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.namespace)) && var.namespace != "default" &&
      !startswith(var.namespace, "kube-") && !startswith(var.namespace, "osmo")
    )
    error_message = "namespace must be a Kubernetes namespace name that is not \"default\" and does not start with \"kube-\" or \"osmo\"."
  }
}

variable "gpu_pools" {
  description = "Node pools EDH jobs may run on, keyed by pool name: each pool's nodes carry the label pai.edh/pool=<name> and the taint pai.edh/dedicated=true:NoSchedule (set in the cluster's own root). Every instance type of a pool has the same number of GPUs."
  type = map(object({
    instance_types = list(string)
    max_nodes      = number
  }))
  validation {
    condition = length(var.gpu_pools) >= 1 && alltrue([
      for k, p in var.gpu_pools : can(regex("^[a-z][a-z0-9-]{0,30}$", k)) && length(p.instance_types) >= 1 &&
      alltrue([for t in p.instance_types : can(regex("^[a-z][a-z0-9-]*\\.[a-z0-9]+$", t))]) &&
      floor(p.max_nodes) == p.max_nodes && p.max_nodes >= 1 && p.max_nodes <= 1000
    ])
    error_message = "gpu_pools needs at least one pool: name of lowercase letters, digits and '-'; at least one instance type; max_nodes a whole number from 1 to 1000."
  }
}

variable "profiles" {
  description = <<-EOT
    Job profiles, keyed by profile id (EDH users name one with PAI_EDH_PROFILE). Each is the exact image (pinned by
    digest; tag_uri is the tag the EDH portal launches) and the job shape: GPUs, cpu and memory (used when the
    job keeps EDH's form defaults; memory is also the minimum), /dev/shm, scratch, pool, run times, arguments,
    the environment names users may set (allowed_env, env_defaults), fixed values (constants) and output variables
    (outputs_env: templates over {outputs.bucket}, {outputs.prefix}, {outputs.uri} and {job.name}).
  EOT
  type = map(object({
    image              = string
    tag_uri            = optional(string)
    gpus               = number
    cpu                = number
    memory_gib         = number
    shm_mib            = optional(number, 2048)
    scratch_gib        = optional(number, 0)
    pool               = optional(string, "gpu")
    max_runtime_s      = number
    default_runtime_s  = optional(number)
    startup_s          = optional(number, 600)
    args               = optional(list(string), [])
    command            = optional(list(string), [])
    allow_command      = optional(bool, false)
    allowed_env        = optional(list(string), [])
    allow_unlisted_env = optional(bool, false)
    constants          = optional(map(string), {})
    env_defaults       = optional(map(string), {})
    outputs_env        = optional(map(string))
    # Informational, for the CLI (`pai edh init --refresh` copies them into edh.eks): the run contract of the image
    # (v1 or none) and the catalog marker PAI_CATALOG (v1/<version>/<12 hex>), which detects drift.
    contract = optional(string)
    marker   = optional(string)
  }))
  validation {
    condition     = length(var.profiles) >= 1 && alltrue([for id in keys(var.profiles) : can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", id))])
    error_message = "profiles needs at least one profile; ids are 3 to 32 lowercase letters, digits or '-', starting with a letter."
  }
  validation {
    condition = alltrue([for id, p in var.profiles : can(regex(
      "^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com(\\.cn)?/([a-z0-9]+([._-][a-z0-9]+)*/)*[a-z0-9]+([._-][a-z0-9]+)*@sha256:[0-9a-f]{64}$",
    p.image))])
    error_message = "Each profile image must be an ECR image pinned by digest: <account>.dkr.ecr.<region>.amazonaws.com/<repository>@sha256:<64 hex>."
  }
  validation {
    condition = alltrue([for id, p in var.profiles : p.tag_uri == null ? true : (
      can(regex("^(.+):[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", p.tag_uri)) &&
      try(regex("^(.+):[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", p.tag_uri)[0], "") == split("@", p.image)[0]
    )])
    error_message = "A profile's tag_uri must be <same registry and repository as image>:<tag>."
  }
  validation {
    condition = alltrue([for id, p in var.profiles :
      floor(p.gpus) == p.gpus && p.gpus >= 1 && p.gpus <= 8 &&
      floor(p.cpu) == p.cpu && p.cpu >= 1 && p.cpu <= 192 &&
      floor(p.memory_gib) == p.memory_gib && p.memory_gib >= 1 && p.memory_gib <= 2048 &&
      floor(p.shm_mib) == p.shm_mib && p.shm_mib >= 64 && p.shm_mib <= p.memory_gib * 1024 &&
      floor(p.scratch_gib) == p.scratch_gib && p.scratch_gib >= 0 && p.scratch_gib <= 4096
    ])
    error_message = "Profile shapes are whole numbers: gpus 1 to 8 (CPU-only jobs are not offered), cpu 1 to 192, memory_gib 1 to 2048, shm_mib from 64 up to the memory, scratch_gib 0 to 4096."
  }
  validation {
    condition = alltrue([for id, p in var.profiles :
      floor(p.max_runtime_s) == p.max_runtime_s && p.max_runtime_s >= 60 && p.max_runtime_s <= 86400 &&
      (p.default_runtime_s == null ? true : (floor(p.default_runtime_s) == p.default_runtime_s && p.default_runtime_s >= 60 && p.default_runtime_s <= p.max_runtime_s)) &&
      floor(p.startup_s) == p.startup_s && p.startup_s >= 0 && p.startup_s <= 7200 &&
      p.max_runtime_s + p.startup_s <= var.max_job_seconds
    ])
    error_message = "Profile run times are whole seconds: max_runtime_s 60 to 86400, default_runtime_s from 60 up to max_runtime_s, startup_s 0 to 7200, and max_runtime_s + startup_s at most max_job_seconds."
  }
  validation {
    condition = alltrue([for id, p in var.profiles :
      (p.contract == null ? true : contains(["v1", "none"], p.contract)) &&
      (p.marker == null ? true : can(regex("^v1/[0-9]{1,6}/[0-9a-f]{12}$", p.marker)))
    ])
    error_message = "A profile's contract is v1 or none, and its marker is the catalog's PAI_CATALOG value v1/<version>/<12 hex>."
  }
  validation {
    condition     = alltrue([for id, p in var.profiles : contains(keys(var.gpu_pools), p.pool)])
    error_message = "Each profile's pool must be a key of gpu_pools."
  }
  validation {
    condition = alltrue([for id, p in var.profiles :
      length(p.args) <= 64 && length(p.command) <= 64 && alltrue([for a in concat(p.args, p.command) : length(a) <= 4096])
    ])
    error_message = "A profile has at most 64 arguments and 64 command words, each at most 4096 characters."
  }
  validation {
    # Users may set the names of allowed_env and env_defaults: plain names, never secret-like (EDH logs every
    # value), never AWS_ or NVIDIA_, and of PAI_ only the run-contract names.
    condition = alltrue([for id, p in var.profiles : alltrue([
      for n in concat(p.allowed_env, keys(p.env_defaults)) :
      can(regex("^[A-Z][A-Z0-9_]{0,63}$", n)) && !can(regex("(?i)(TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL)", n)) &&
      !startswith(n, "AWS_") && !startswith(n, "NVIDIA_") &&
      (!startswith(n, "PAI_") || contains(["PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_PROFILE", "PAI_EDH_TIMEOUT_SECONDS"], n))
    ])])
    error_message = "allowed_env and env_defaults names are [A-Z][A-Z0-9_]* names that are not secret-like (TOKEN, SECRET, KEY, PASSWORD, CREDENTIAL), do not start with AWS_ or NVIDIA_, and of the PAI_ names only PAI_RUN_ID, PAI_RUN_META, PAI_EDH_PROFILE and PAI_EDH_TIMEOUT_SECONDS."
  }
  validation {
    condition = alltrue([for id, p in var.profiles : alltrue([
      for n in concat(keys(p.constants), keys(p.outputs_env == null ? {} : p.outputs_env)) :
      can(regex("^[A-Z][A-Z0-9_]{0,63}$", n)) && !can(regex("(?i)(TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL)", n)) &&
      !startswith(n, "AWS_") && !startswith(n, "NVIDIA_") &&
      !contains(["PAI_EDH_PROFILE", "PAI_BACKEND", "PAI_EDH_JOB", "PAI_EDH_OWNER", "PAI_EDH_JOB_UID", "PAI_EDH_TIMEOUT_SECONDS", "PAI_RUN_ID", "PAI_RUN_META"], n) &&
      !contains(concat(p.allowed_env, keys(p.env_defaults)), n)
    ])])
    error_message = "constants and outputs_env names are [A-Z][A-Z0-9_]* names that are not secret-like, do not start with AWS_ or NVIDIA_, are not names the policy or the user sets (PAI_EDH_*, PAI_BACKEND, PAI_RUN_ID, PAI_RUN_META), and are not in allowed_env or env_defaults."
  }
  validation {
    condition = alltrue([for id, p in var.profiles :
      length(setintersection(toset(keys(p.constants)), toset(keys(p.outputs_env == null ? {} : p.outputs_env)))) == 0 &&
      alltrue([for v in concat(values(p.constants), values(p.env_defaults)) : length(v) <= 32768])
    ])
    error_message = "A name is either a constant or an output variable, and constant and default values are at most 32768 characters."
  }
  validation {
    condition = alltrue([for id, p in var.profiles : alltrue([
      for t in values(p.outputs_env == null ? {} : p.outputs_env) :
      can(regex("^([A-Za-z0-9_./:=@+-]|\\{(outputs\\.bucket|outputs\\.prefix|outputs\\.uri|job\\.name)\\})*$", t))
    ])])
    error_message = "outputs_env values are letters, digits and _./:=@+- with the placeholders {outputs.bucket}, {outputs.prefix}, {outputs.uri} and {job.name}."
  }
}

variable "limits" {
  description = "Per-container bounds: max_cpu (vCPUs) and max_memory_gib. null means the largest instance type of the pools."
  type = object({
    max_cpu        = optional(number)
    max_memory_gib = optional(number)
  })
  default = {}
  validation {
    condition = (
      (var.limits.max_cpu == null ? true : (floor(var.limits.max_cpu) == var.limits.max_cpu && var.limits.max_cpu >= 1)) &&
      (var.limits.max_memory_gib == null ? true : (floor(var.limits.max_memory_gib) == var.limits.max_memory_gib && var.limits.max_memory_gib >= 1))
    )
    error_message = "limits.max_cpu and limits.max_memory_gib are whole numbers of at least 1."
  }
}

variable "quota" {
  description = "Namespace quota. gpus = 0 is the kill switch: no new EDH job gets a GPU. null fields mean the pools' capacity (max_nodes times the GPUs, vCPUs and memory of the largest instance type); jobs counts finished Jobs too until their TTL removes them."
  type = object({
    gpus       = optional(number)
    cpu        = optional(number)
    memory_gib = optional(number)
    jobs       = optional(number, 100)
    pods       = optional(number)
  })
  default = {}
  validation {
    condition = alltrue([for v in [var.quota.gpus, var.quota.cpu, var.quota.memory_gib, var.quota.jobs, var.quota.pods] :
    v == null ? true : (floor(v) == v && v >= 0)])
    error_message = "quota values are whole numbers of at least 0."
  }
}

variable "max_job_seconds" {
  description = "Upper bound of every Job's activeDeadlineSeconds (a profile's max_runtime_s plus startup_s must fit). The default, 93600, fits every valid profile (86400 s of run time plus 7200 s of start-up)."
  type        = number
  default     = 93600
  validation {
    condition     = floor(var.max_job_seconds) == var.max_job_seconds && var.max_job_seconds >= 600 && var.max_job_seconds <= 172800
    error_message = "max_job_seconds must be a whole number from 600 to 172800."
  }
}

variable "job_ttl_seconds" {
  description = "How long a finished Job stays listed in EDH before Kubernetes removes it."
  type        = number
  default     = 86400
  validation {
    condition     = floor(var.job_ttl_seconds) == var.job_ttl_seconds && var.job_ttl_seconds >= 600 && var.job_ttl_seconds <= 604800
    error_message = "job_ttl_seconds must be a whole number from 600 to 604800."
  }
}

variable "priority_value" {
  description = "Value of the priority class of EDH jobs: below PAI's own workloads (0) and above the Cluster Autoscaler's cutoff for expendable pods (-10), so the autoscaler still scales up for them. Jobs never preempt."
  type        = number
  default     = -5
  validation {
    condition     = floor(var.priority_value) == var.priority_value && var.priority_value > -10 && var.priority_value < 0
    error_message = "priority_value must be a whole number from -9 to -1."
  }
}

variable "default_ephemeral_storage_gib" {
  description = "Ephemeral storage request and limit of a job container whose profile sets no scratch_gib."
  type        = number
  default     = 20
  validation {
    condition     = floor(var.default_ephemeral_storage_gib) == var.default_ephemeral_storage_gib && var.default_ephemeral_storage_gib >= 1 && var.default_ephemeral_storage_gib <= 4096
    error_message = "default_ephemeral_storage_gib must be a whole number from 1 to 4096."
  }
}

variable "outputs" {
  description = "Where jobs write: bucket and key prefix. Each profile writes only under <prefix><profile>/ (the CHECKPOINT_PREFIX of each job is <prefix><profile>/<job name>)."
  type = object({
    bucket = string
    prefix = optional(string, "edh-runs/")
  })
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.outputs.bucket)) && can(regex("^([a-z0-9][a-z0-9._-]*/)+$", var.outputs.prefix))
    error_message = "outputs.bucket must be an S3 bucket name and outputs.prefix one or more path segments, each ending in '/'."
  }
}

variable "s3_read_prefixes" {
  description = "Extra S3 locations jobs may read (datasets, models): bucket and key prefix (\"\" for the whole bucket)."
  type = list(object({
    bucket = string
    prefix = string
  }))
  default = []
  validation {
    condition = alltrue([for r in var.s3_read_prefixes :
    can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", r.bucket)) && can(regex("^([A-Za-z0-9!_.*'()-]+/)*$", r.prefix))])
    error_message = "s3_read_prefixes entries need an S3 bucket name and a prefix of path segments that each end in '/' (or \"\")."
  }
}

variable "records" {
  description = "The run-records bucket of the training-job catalog (the bucket that edh-on-aws/infra publishes in /<project_name>/edh/job-catalog and names in every run contract), and its customer managed KMS key, if any. The job role then writes each profile's own records (v1/runs/<profile>/*, v1/logs/<profile>/*, v1/index/*/<profile>/*) and reads v1/runs/<profile>/* (the run wrapper's conflict check, which keeps a reused Job name from writing over an earlier run's outputs). The bucket refuses record writes from roles outside <prefix>edh-eks-*-job, so name_prefix must equal the Batch front door's prefix. null: no record grants (profiles without the run contract)."
  type = object({
    bucket      = string
    kms_key_arn = optional(string)
  })
  default = null
  validation {
    condition = var.records == null ? true : (
      can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.records.bucket)) &&
      (var.records.kms_key_arn == null ? true : can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$", var.records.kms_key_arn)))
    )
    error_message = "records.bucket must be an S3 bucket name, and records.kms_key_arn a KMS key ARN or null."
  }
}

variable "kms_key_arns" {
  description = "Customer managed KMS keys of the buckets jobs read and write (decrypt and generate data keys through S3 only)."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for k in var.kms_key_arns : can(regex("^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$", k))])
    error_message = "kms_key_arns must hold KMS key ARNs."
  }
}

variable "egress_except_cidrs" {
  description = "Further IPv4 ranges that job pods may not reach (added to the private, shared and link-local ranges and to every CIDR of the cluster's VPC and its service range)."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for c in var.egress_except_cidrs : can(cidrnetmask(c)) && tonumber(split("/", c)[1]) > 0])
    error_message = "egress_except_cidrs must hold IPv4 CIDRs with a prefix length above 0."
  }
}

variable "egress_allow_cidrs" {
  description = "Private IPv4 ranges job pods may reach on TCP 443, for interface VPC endpoints a job needs (for example S3 over PrivateLink). Empty by default: the S3 gateway endpoint uses public S3 addresses."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for c in var.egress_allow_cidrs : can(cidrnetmask(c)) && tonumber(split("/", c)[1]) >= 16])
    error_message = "egress_allow_cidrs must hold IPv4 CIDRs of /16 or narrower."
  }
}

variable "viewer_principal_arns" {
  description = "Optional IAM roles (for example the engineers' role) that get read access to the job namespace (jobs, pods, pod logs, events) through their own EKS access entry. A role that already has an access entry on the cluster cannot get a second one."
  type        = list(string)
  default     = []
  validation {
    # Roles only: IAM users would mean long-lived credentials.
    condition     = alltrue([for a in var.viewer_principal_arns : can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", a))])
    error_message = "viewer_principal_arns must hold IAM role ARNs."
  }
}

variable "tags" {
  description = "Tags added to the AWS resources of the front door."
  type        = map(string)
  default     = {}
}
