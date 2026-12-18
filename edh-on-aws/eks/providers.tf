provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = var.project_name
      Environment = var.environment
      Component   = "edh-eks-front-door"
    }
  }
}

# The cluster API with the caller's own AWS identity: `aws eks get-token` signs a short-lived token (SigV4), TLS is
# verified against the cluster's CA, and nothing secret is passed on the command line. The identity that applies
# needs cluster-admin rights on this cluster (for example an access entry of the cluster's own root). For a cluster
# with a private endpoint only, run Terraform inside the VPC (an EDH desktop, a VPN, or a CI runner in the VPC).
provider "kubernetes" {
  host                   = data.aws_eks_cluster.this.endpoint
  cluster_ca_certificate = base64decode(data.aws_eks_cluster.this.certificate_authority[0].data)

  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", var.cluster_name, "--region", var.aws_region]
  }
}
