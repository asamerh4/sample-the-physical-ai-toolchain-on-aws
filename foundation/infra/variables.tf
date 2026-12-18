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

variable "network_mode" {
  description = "create (default): the Foundation builds its own VPC (10.1.0.0/16, one NAT gateway). existing: it builds no network and publishes the VPC and private subnets named by existing_network_release_parameter, for example the PAI subnets in an EDH cluster's VPC (edh-on-aws/). Choose it before the first apply: switching a deployed Foundation from create to existing removes its own VPC."
  type        = string
  default     = "create"

  validation {
    condition     = contains(["create", "existing"], var.network_mode)
    error_message = "network_mode is create or existing."
  }
}

variable "existing_network_release_parameter" {
  description = "With network_mode = existing: the SSM parameter holding {vpc_id, private_subnet_ids} as JSON. edh-on-aws/ writes /<project_name>/edh/network-release."
  type        = string
  default     = null
}
