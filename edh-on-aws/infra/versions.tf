terraform {
  # 1.9 allows validations that refer to other variables; 1.7 adds mock providers for `terraform test`.
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # Pessimistic constraint on the major version, as in isaac-lab-arena-on-aws: patch and minor releases of
      # 6.x are accepted, 7.x is refused. The lock file in this directory pins the exact build.
      version = "~> 6.64"
    }
    local = {
      source = "hashicorp/local"
      # Writes the one-time setup bundle into ./build (ignored by Git).
      version = "~> 2.5"
    }
  }
}
