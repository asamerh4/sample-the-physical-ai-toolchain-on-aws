terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # Same pin as edh-on-aws/infra: 6.x patch and minor releases, never 7.x. The lock file pins the build.
      version = "~> 6.64"
    }
  }
}
