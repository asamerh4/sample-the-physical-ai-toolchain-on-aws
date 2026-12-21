variable "aws_region" {
  description = "Region of the EDH cluster (and of the subnet below)."
  type        = string
}

variable "subnet_id" {
  description = "A private subnet with outbound internet access (for example one of PAI's subnets); the laptop gets no public address and no inbound rules."
  type        = string
}

variable "edh_token_secret_arn" {
  description = "ARN of the Secrets Manager secret with the test user's EDH token (the JSON that `pai edh login` stores, or a plain token); the laptop may read only this secret."
  type        = string
}

variable "name_prefix" {
  description = "Prefix of the laptop's names (role, instance profile, security group, instance)."
  type        = string
  default     = "pai-newcomer"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name_prefix))
    error_message = "name_prefix: 3 to 31 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "instance_type" {
  description = "Size of the laptop. The journey needs no GPU."
  type        = string
  default     = "t3.medium"
}
