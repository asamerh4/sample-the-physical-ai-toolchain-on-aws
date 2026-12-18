terraform {
  # 1.9 allows validations that refer to other variables; 1.7 adds mock providers for `terraform test`.
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0, < 7.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = ">= 2.32, < 4.0"
    }
  }
}
