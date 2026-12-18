variable "aws_region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "us-east-1"
}

variable "environment" {
  description = "Environment name (dev, staging, prod)"
  type        = string
  default     = "dev"
}

variable "project_name" {
  description = "Project name prefix for all resources"
  type        = string
  default     = "physical-ai"
}

variable "dlc_account_id" {
  description = "AWS account hosting the Deep Learning Container images SageMaker jobs start from. A variable rather than a literal because the DLC registry account differs by Region - a deployment outside the default Region needs the matching account or ECR pulls fail with AccessDenied."
  type        = string
  default     = "763104351884"
}

variable "edh_cluster_ids" {
  description = "Optional (EDH integration, edh-on-aws/): EDH cluster ids whose portal may list the PAI ECR repositories (EDH's tag edh:visibility:<cluster_id>=true). Needed only for EKS jobs launched from the EDH portal; the pai CLI does not need it. Default: none."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.edh_cluster_ids : can(regex("^edh-[A-Za-z0-9]{1,32}$", id))])
    error_message = "edh_cluster_ids are EDH cluster ids such as edh-<name>."
  }
}
