# Network reach of EDH job pods. Pods get VPC addresses, so without this policy they could reach every pod, node,
# database and service in the VPC (and in peered networks). The policy allows nothing in, and out only:
#   - DNS to the cluster's CoreDNS pods;
#   - the EKS Pod Identity agent (169.254.170.23, TCP 80) for AWS credentials;
#   - TCP 443 to public addresses: the IPv4 block below excepts every private, shared and link-local range (which
#     also excepts the instance metadata service), every CIDR of the cluster's VPC and its service range. The S3
#     gateway endpoint that EDH's installer creates uses public S3 addresses, so S3 works through it;
#   - optionally, TCP 443 to listed private ranges (egress_allow_cidrs), for interface VPC endpoints.
# Enforcement needs the VPC CNI's network policy support (enableNetworkPolicy), set in the cluster's own root; the
# check in checks.tf warns when it is off.

resource "kubernetes_network_policy_v1" "jobs" {
  metadata {
    name      = "pai-edh-jobs"
    namespace = kubernetes_namespace_v1.jobs.metadata[0].name
    labels    = local.k8s_labels
  }

  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]

    egress {
      to {
        namespace_selector {
          match_labels = { "kubernetes.io/metadata.name" = "kube-system" }
        }
        pod_selector {
          match_labels = { "k8s-app" = "kube-dns" }
        }
      }
      ports {
        protocol = "UDP"
        port     = "53"
      }
      ports {
        protocol = "TCP"
        port     = "53"
      }
    }

    egress {
      to {
        ip_block {
          cidr = "169.254.170.23/32"
        }
      }
      ports {
        protocol = "TCP"
        port     = "80"
      }
    }

    egress {
      to {
        ip_block {
          # Egress only, and only to public addresses: every private and VPC range is excepted.
          cidr   = "0.0.0.0/0"
          except = local.egress_except
        }
      }
      ports {
        protocol = "TCP"
        port     = "443"
      }
    }

    dynamic "egress" {
      for_each = length(var.egress_allow_cidrs) > 0 ? [1] : []
      content {
        dynamic "to" {
          for_each = sort(var.egress_allow_cidrs)
          content {
            ip_block {
              cidr = to.value
            }
          }
        }
        ports {
          protocol = "TCP"
          port     = "443"
        }
      }
    }
  }
}
