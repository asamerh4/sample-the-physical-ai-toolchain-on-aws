terraform {
  # 1.9 allows validations that refer to other variables; 1.7 adds mock providers for `terraform test`.
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # Pessimistic constraint on the major version, as in edh-on-aws/infra. The lock file pins the exact build.
      version = "~> 6.64"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 3.6"
    }
  }
}
