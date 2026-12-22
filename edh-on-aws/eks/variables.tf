# Inputs of the EKS front-door root: one state per exposed PAI cluster. Everything an adopter decides is here; what
# can be discovered (EDH's cluster id and controller role from the parameters that edh-on-aws/infra publishes, the
# buckets from the Foundation, the EDH pools from the cluster's node groups) is discovered when left null.

variable "aws_region" {
  description = "Region of the EDH cluster and of the PAI cluster (they share one account and Region). No default: the root never guesses a Region."
  type        = string
  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be a Region name such as <area>-<direction>-<number>."
  }
}

variable "project_name" {
  description = "PAI project name, as for the Foundation and edh-on-aws/infra."
  type        = string
  default     = "physical-ai"
}

variable "environment" {
  description = "PAI environment name."
  type        = string
  default     = "dev"
}

variable "cluster_name" {
  description = "Name of the PAI EKS cluster to expose (for example the Cosmos cluster, <project>-<environment>-cosmos3)."
  type        = string
}

variable "edh_cluster_ids" {
  description = "EDH cluster ids whose Jobs this cluster runs. null means the one edh-on-aws/infra serves (/<project_name>/edh/cluster-id). Two only during an EDH blue/green overlap."
  type        = list(string)
  default     = null
}

variable "edh_controller_role_arns" {
  description = "EDH cluster id to the ARN of its controller role (ControllerIAMRoleArn). An id without an entry uses /<project_name>/edh/controller-role-arn, which edh-on-aws/infra publishes for the cluster it serves."
  type        = map(string)
  default     = {}
}

variable "namespace" {
  description = "Namespace of EDH's Jobs."
  type        = string
  default     = "edh-jobs"
}

variable "gpu_pools" {
  description = "EDH node pools (pool name to instance types and maximum nodes). null means discovered: every managed node group of the cluster with the label pai.edh/pool, set by the cluster's own root."
  type = map(object({
    instance_types = list(string)
    max_nodes      = number
  }))
  default = null
}

variable "profiles" {
  description = "Job profiles in the module's format (see edh-on-aws/modules/eks-front-door/variables.tf). They override catalog profiles of the same id."
  type        = any
  default     = {}
}

variable "catalog_profiles_json" {
  description = "Job profiles from the training-job catalog: the output catalog_eks_profiles of edh-on-aws/infra (terraform -chdir=../infra output -raw catalog_eks_profiles). null: none."
  type        = string
  default     = null
  validation {
    condition     = var.catalog_profiles_json == null ? true : can(keys(jsondecode(var.catalog_profiles_json)))
    error_message = "catalog_profiles_json must be a JSON object of profiles (the output catalog_eks_profiles of edh-on-aws/infra)."
  }
}

variable "outputs_bucket" {
  description = "Bucket jobs write their outputs to. null means the Foundation's checkpoints bucket (/<project_name>/checkpoints-bucket)."
  type        = string
  default     = null
}

variable "outputs_prefix" {
  description = "Key prefix of the outputs; each profile writes under <prefix><profile>/."
  type        = string
  default     = "edh-runs/"
}

variable "s3_read_prefixes" {
  description = "S3 locations jobs may read. null means the Foundation's datasets bucket (/<project_name>/datasets-bucket), read only."
  type = list(object({
    bucket = string
    prefix = string
  }))
  default = null
}

variable "records_bucket" {
  description = "The training-job catalog's run-records bucket, which catalog jobs on this cluster write their run records to (the run contract names it). null means the one that edh-on-aws/infra publishes in /<project_name>/edh/job-catalog. Needed by every catalog profile with the run contract: without it the records, the conflict check against a reused Job name and the deadline's first start are lost."
  type        = string
  default     = null
}

variable "records_kms_key_arn" {
  description = "The customer managed KMS key of the run-records bucket (catalog_records_kms_key_arn of edh-on-aws/infra), if it has one."
  type        = string
  default     = null
}

variable "kms_key_arns" {
  description = "Customer managed KMS keys of those buckets, if any."
  type        = list(string)
  default     = []
}

variable "quota" {
  description = "Namespace quota (gpus = 0 is the kill switch); null fields mean the pools' capacity."
  type = object({
    gpus       = optional(number)
    cpu        = optional(number)
    memory_gib = optional(number)
    jobs       = optional(number, 100)
    pods       = optional(number)
  })
  default = {}
}

variable "limits" {
  description = "Per-container CPU and memory bounds; null fields mean the largest instance type of the pools."
  type = object({
    max_cpu        = optional(number)
    max_memory_gib = optional(number)
  })
  default = {}
}

variable "max_job_seconds" {
  description = "Upper bound of every Job's deadline. The default, 93600 (26 hours), fits every valid profile: up to 86400 s of\nrun time plus up to 7200 s of start-up. Lower it to cap the catalog's longest jobs."
  type        = number
  default     = 93600
}

variable "job_ttl_seconds" {
  description = "How long finished Jobs stay listed."
  type        = number
  default     = 86400
}

variable "egress_except_cidrs" {
  description = "Further IPv4 ranges job pods may not reach."
  type        = list(string)
  default     = []
}

variable "egress_allow_cidrs" {
  description = "Private IPv4 ranges job pods may reach on TCP 443 (interface VPC endpoints)."
  type        = list(string)
  default     = []
}

variable "viewer_principal_arns" {
  description = "IAM roles that get read access to the job namespace through their own access entry."
  type        = list(string)
  default     = []
}

variable "name_prefix" {
  description = "Prefix of IAM role names; null means \"pai-<environment>-\"."
  type        = string
  default     = null
}

variable "tags" {
  description = "Extra tags of the AWS resources."
  type        = map(string)
  default     = {}
}
