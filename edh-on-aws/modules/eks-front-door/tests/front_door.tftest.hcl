# Run with `terraform test` from edh-on-aws/modules/eks-front-door. Both providers are mocked: no AWS credentials, no
# cluster, nothing is created. The runs prove what the module plans (objects, rights, limits) and which inputs and
# clusters it refuses; they do not prove that EKS or Kubernetes accept the objects (that is the live check). The
# admission policies' CEL is tested in tests/edh/test_eks_admission.py.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111122223333"
      arn        = "arn:aws:iam::111122223333:role/pai-admin"
      user_id    = "AROAEXAMPLEEXAMPLE"
    }
  }
  mock_data "aws_partition" {
    defaults = {
      partition          = "aws"
      dns_suffix         = "amazonaws.com"
      reverse_dns_prefix = "com.amazonaws"
    }
  }
  mock_data "aws_eks_cluster" {
    defaults = {
      arn      = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version  = "1.36"
      endpoint = "https://EXAMPLE.gr7.eu-west-1.eks.amazonaws.com"
      access_config = [{
        authentication_mode                         = "API_AND_CONFIG_MAP"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{
        ip_family              = "ipv4"
        service_ipv4_cidr      = "172.20.0.0/16"
        service_ipv6_cidr      = ""
        elastic_load_balancing = []
      }]
      vpc_config = [{
        vpc_id                    = "vpc-1aaaaaaaaaaaaaaaa"
        cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa"
        control_plane_egress_mode = ""
        endpoint_private_access   = true
        endpoint_public_access    = false
        public_access_cidrs       = []
        security_group_ids        = []
        subnet_ids                = []
      }]
    }
  }
  mock_data "aws_vpc" {
    defaults = {
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-1aaaaaaaaaaaaaaaa", cidr_block = "10.40.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-1bbbbbbbbbbbbbbbb", cidr_block = "100.70.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-1cccccccccccccccc", cidr_block = "10.90.0.0/16", state = "disassociated" },
      ]
    }
  }
  # One-GPU instance types unless a run overrides one.
  mock_data "aws_ec2_instance_type" {
    defaults = {
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
      default_vcpus           = 16
      memory_size             = 131072
      supported_architectures = ["x86_64"]
    }
  }
  # Mocked applies need valid ARNs where the provider validates them.
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111122223333:role/physical-ai/pai-dev-edh-eks-physical-ai-dev-cosmos3-job"
    }
  }
  mock_data "aws_eks_addon" {
    defaults = {
      addon_version        = "v1.3.0-eksbuild.1"
      configuration_values = "{\"enableNetworkPolicy\":\"true\"}"
    }
  }
}

mock_provider "kubernetes" {}

variables {
  cluster_name             = "physical-ai-dev-cosmos3"
  edh_cluster_ids          = ["edh-example"]
  edh_controller_role_arns = ["arn:aws:iam::111122223333:role/edh-example-ControllerRole"]
  gpu_pools = {
    gpu = { instance_types = ["g6e.4xlarge", "g7.4xlarge"], max_nodes = 2 }
  }
  outputs          = { bucket = "physical-ai-dev-checkpoints-111122223333" }
  s3_read_prefixes = [{ bucket = "physical-ai-dev-datasets-111122223333", prefix = "lerobot/" }]
  profiles = {
    gpu-check = {
      image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
      tag_uri       = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab:3.0.0-run1"
      gpus          = 1
      cpu           = 4
      memory_gib    = 16
      max_runtime_s = 1800
    }
    isaac-lab-ppo = {
      image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
      gpus          = 1
      cpu           = 8
      memory_gib    = 60
      scratch_gib   = 100
      max_runtime_s = 28800
      allowed_env   = ["NUM_ENVS", "TASK"]
    }
  }
}

run "front_door_objects" {
  # A mocked apply: the metadata depends on values that are known only after apply (the role ARN).
  command = apply

  # Access: EDH's controller role, one group, STANDARD, and no access policy anywhere in the module.
  assert {
    condition = (
      aws_eks_access_entry.edh_controller["arn:aws:iam::111122223333:role/edh-example-ControllerRole"].type == "STANDARD" &&
      aws_eks_access_entry.edh_controller["arn:aws:iam::111122223333:role/edh-example-ControllerRole"].kubernetes_groups == toset(["pai-edh-submitters"]) &&
      length(aws_eks_access_entry.viewer) == 0
    )
    error_message = "EDH's controller role gets one STANDARD access entry in the group pai-edh-submitters."
  }
  # RBAC: exactly the five calls EDH makes, in the job namespace.
  assert {
    condition = (
      length(kubernetes_role_v1.submitter.rule) == 2 &&
      kubernetes_role_v1.submitter.rule[0].api_groups == toset(["batch"]) &&
      kubernetes_role_v1.submitter.rule[0].resources == toset(["jobs"]) &&
      kubernetes_role_v1.submitter.rule[0].verbs == toset(["create", "delete", "get", "list"]) &&
      kubernetes_role_v1.submitter.rule[1].api_groups == toset([""]) &&
      kubernetes_role_v1.submitter.rule[1].resources == toset(["pods"]) &&
      kubernetes_role_v1.submitter.rule[1].verbs == toset(["list"]) &&
      kubernetes_role_v1.submitter.metadata[0].namespace == "edh-jobs"
    )
    error_message = "The submitter Role grants jobs create, delete, get, list and pods list in edh-jobs, nothing else."
  }
  assert {
    condition = (
      kubernetes_role_binding_v1.submitter.subject[0].kind == "Group" &&
      kubernetes_role_binding_v1.submitter.subject[0].name == "pai-edh-submitters" &&
      kubernetes_role_binding_v1.submitter.role_ref[0].kind == "Role" &&
      length(kubernetes_role_binding_v1.submitter.subject) == 1
    )
    error_message = "The binding gives the Role to the group pai-edh-submitters only."
  }
  # Namespace and identities.
  assert {
    condition = (
      kubernetes_namespace_v1.jobs.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "baseline" &&
      kubernetes_namespace_v1.jobs.metadata[0].labels["pod-security.kubernetes.io/warn"] == "restricted" &&
      kubernetes_default_service_account_v1.jobs.automount_service_account_token == false &&
      kubernetes_service_account_v1.job.automount_service_account_token == false &&
      kubernetes_service_account_v1.job.metadata[0].name == "pai-edh-job"
    )
    error_message = "The namespace enforces Pod Security baseline, and no service account mounts an API token."
  }
  # Network: nothing in; DNS, the Pod Identity agent, and TCP 443 to public addresses only.
  assert {
    condition = (
      kubernetes_network_policy_v1.jobs.spec[0].policy_types == tolist(["Ingress", "Egress"]) &&
      length(kubernetes_network_policy_v1.jobs.spec[0].ingress) == 0 &&
      length(kubernetes_network_policy_v1.jobs.spec[0].egress) == 3 &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[0].to[0].pod_selector[0].match_labels == tomap({ "k8s-app" = "kube-dns" }) &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[1].to[0].ip_block[0].cidr == "169.254.170.23/32" &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[1].ports[0].port == "80" &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[2].ports[0].port == "443" &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[2].to[0].ip_block[0].cidr == "0.0.0.0/0"
    )
    error_message = "Egress is DNS, the Pod Identity agent on TCP 80, and TCP 443; no ingress rule."
  }
  assert {
    condition = kubernetes_network_policy_v1.jobs.spec[0].egress[2].to[0].ip_block[0].except == tolist([
      "10.0.0.0/8", "10.40.0.0/16", "100.64.0.0/10", "100.70.0.0/16", "169.254.0.0/16", "172.16.0.0/12", "172.20.0.0/16", "192.168.0.0/16",
    ])
    error_message = "TCP 443 excepts the private, shared and link-local ranges, every associated VPC CIDR and the service range."
  }
  # Limits.
  assert {
    condition = kubernetes_resource_quota_v1.jobs.spec[0].hard == tomap({
      "requests.nvidia.com/gpu" = "2", "requests.cpu" = "32", "limits.cpu" = "32", "requests.memory" = "256Gi",
      "limits.memory"           = "256Gi", "count/jobs.batch" = "100", "pods" = "10"
    })
    error_message = "The quota is the pool's capacity: 2 nodes of 1 GPU, 16 vCPUs and 128 GiB."
  }
  assert {
    condition = (
      kubernetes_limit_range_v1.jobs.spec[0].limit[0].max == tomap({ cpu = "16", memory = "128Gi", "nvidia.com/gpu" = "1", "ephemeral-storage" = "100Gi" }) &&
      # Kubernetes would default cpu, memory and GPUs to their maximum; stating that keeps the plan clean.
      kubernetes_limit_range_v1.jobs.spec[0].limit[0].default == tomap({ cpu = "16", memory = "128Gi", "nvidia.com/gpu" = "1", "ephemeral-storage" = "20Gi" }) &&
      kubernetes_limit_range_v1.jobs.spec[0].limit[0].default_request == kubernetes_limit_range_v1.jobs.spec[0].limit[0].default
    )
    error_message = "Per container at most the largest node's CPU and memory and the pool's GPUs, with those maxima stated as defaults (as Kubernetes would set them), and a default for ephemeral storage."
  }
  assert {
    condition = (
      kubernetes_priority_class_v1.jobs.value == -5 && kubernetes_priority_class_v1.jobs.preemption_policy == "Never" &&
      kubernetes_priority_class_v1.jobs.global_default == false
    )
    error_message = "EDH jobs have priority -5 and never preempt."
  }
  # Identity: Pod Identity for this cluster only; S3 read on the inputs, write only under each profile's prefix.
  assert {
    condition = jsondecode(aws_iam_role.job.assume_role_policy).Statement == [{
      Sid       = "EksPodIdentityForEdhJobs"
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringEquals = { "aws:SourceAccount" = "111122223333" }
        ArnEquals    = { "aws:SourceArn" = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3" }
      }
    }]
    error_message = "Only EKS Pod Identity of this cluster in this account may assume the job role."
  }
  assert {
    condition = (
      aws_iam_role.job.name == "pai-dev-edh-eks-physical-ai-dev-cosmos3-job" && aws_iam_role.job.path == "/physical-ai/" &&
      jsondecode(aws_iam_role_policy.job.policy).Statement[2] == {
        Sid = "WriteOwnOutputs", Effect = "Allow", Action = ["s3:AbortMultipartUpload", "s3:GetObject", "s3:PutObject"]
        Resource = [
          "arn:aws:s3:::physical-ai-dev-checkpoints-111122223333/edh-runs/gpu-check/*",
          "arn:aws:s3:::physical-ai-dev-checkpoints-111122223333/edh-runs/isaac-lab-ppo/*",
        ]
      } &&
      jsondecode(aws_iam_role_policy.job.policy).Statement[1].Condition == { StringLike = { "s3:prefix" = ["lerobot/*"] } } &&
      length(jsondecode(aws_iam_role_policy.job.policy).Statement) == 4
    )
    error_message = "The job role reads the inputs and writes only under edh-runs/<profile>/."
  }
  assert {
    condition = !anytrue([for s in jsondecode(aws_iam_role_policy.job.policy).Statement : anytrue([for a in s.Action :
    can(regex("Delete|secretsmanager:|ecr:|\\*", a))])])
    error_message = "The job role has no delete, no Secrets Manager, no ECR and no wildcard action."
  }
  assert {
    condition = (
      aws_eks_pod_identity_association.job.namespace == "edh-jobs" &&
      aws_eks_pod_identity_association.job.service_account == "pai-edh-job"
    )
    error_message = "The Pod Identity association covers the job service account in the job namespace."
  }
  # Admission: the rendered policies, unchanged.
  assert {
    condition = (
      kubernetes_manifest.job_shape.manifest.kind == "MutatingAdmissionPolicy" &&
      kubernetes_manifest.guard.manifest.kind == "ValidatingAdmissionPolicy" &&
      kubernetes_manifest.guard_binding.manifest.spec.validationActions == ["Deny"] &&
      kubernetes_manifest.job_shape_binding.manifest.spec.policyName == "pai-edh-job-shape" &&
      kubernetes_manifest.guard.manifest.spec.matchConstraints.namespaceSelector.matchLabels["kubernetes.io/metadata.name"] == "edh-jobs"
    )
    error_message = "Both admission policies and their bindings are created for the job namespace."
  }
  # Metadata, written last.
  assert {
    condition = (
      aws_ssm_parameter.front_door.name == "/physical-ai/edh/eks/physical-ai-dev-cosmos3" &&
      jsondecode(aws_ssm_parameter.front_door.value).ready == true &&
      jsondecode(aws_ssm_parameter.front_door.value).edh_cluster_ids == ["edh-example"] &&
      keys(jsondecode(aws_ssm_parameter.front_door.value).profiles) == ["gpu-check", "isaac-lab-ppo"] &&
      jsondecode(aws_ssm_parameter.front_door.value).pools.gpu.gpus_per_node == 1
    )
    error_message = "The metadata parameter says ready and lists the EDH cluster ids, the profiles and the pools."
  }
}

run "kill_switch" {
  command = plan

  variables {
    quota = { gpus = 0 }
  }

  assert {
    condition     = kubernetes_resource_quota_v1.jobs.spec[0].hard["requests.nvidia.com/gpu"] == "0" && kubernetes_resource_quota_v1.jobs.spec[0].hard["pods"] == "10"
    error_message = "quota.gpus = 0 admits no GPU pod."
  }
}

run "four_gpu_pool" {
  command = apply

  override_data {
    target = data.aws_ec2_instance_type.pool["g6e.12xlarge"]
    values = {
      gpus                    = [{ count = 4, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
      default_vcpus           = 48
      memory_size             = 393216
      supported_architectures = ["x86_64"]
    }
  }

  variables {
    gpu_pools = {
      gpu    = { instance_types = ["g6e.4xlarge"], max_nodes = 2 }
      gpu-4x = { instance_types = ["g6e.12xlarge"], max_nodes = 1 }
    }
    profiles = {
      gr00t-4gpu = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/gr00t@sha256:2222222222222222222222222222222222222222222222222222222222222222"
        gpus          = 4
        cpu           = 40
        memory_gib    = 160
        pool          = "gpu-4x"
        max_runtime_s = 43200
      }
    }
  }

  assert {
    condition = (
      kubernetes_resource_quota_v1.jobs.spec[0].hard["requests.nvidia.com/gpu"] == "6" &&
      kubernetes_limit_range_v1.jobs.spec[0].limit[0].max["nvidia.com/gpu"] == "4" &&
      kubernetes_limit_range_v1.jobs.spec[0].limit[0].max["cpu"] == "48" &&
      jsondecode(aws_ssm_parameter.front_door.value).pools["gpu-4x"].gpus_per_node == 4
    )
    error_message = "GPUs per node come from the instance type; the quota adds up the pools."
  }
}

run "egress_allow_list_and_viewers_and_keys" {
  command = plan

  variables {
    egress_allow_cidrs    = ["10.40.1.0/24"]
    viewer_principal_arns = ["arn:aws:iam::111122223333:role/PAI-Developer"]
    kms_key_arns          = ["arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-000000000000"]
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.jobs.spec[0].egress) == 4 &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[3].to[0].ip_block[0].cidr == "10.40.1.0/24" &&
      kubernetes_network_policy_v1.jobs.spec[0].egress[3].ports[0].port == "443"
    )
    error_message = "egress_allow_cidrs adds TCP 443 to those private ranges only."
  }
  assert {
    condition = (
      aws_eks_access_entry.viewer["arn:aws:iam::111122223333:role/PAI-Developer"].kubernetes_groups == toset(["pai-edh-viewers"]) &&
      kubernetes_role_v1.viewer[0].rule[1].resources == toset(["events", "pods", "pods/log"]) &&
      alltrue([for r in kubernetes_role_v1.viewer[0].rule : r.verbs == toset(["get", "list", "watch"])])
    )
    error_message = "Viewers get read access to jobs, pods, pod logs and events in the namespace, nothing else."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.job.policy).Statement[4] == {
      Sid       = "UseBucketKeysThroughS3", Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"]
      Resource  = ["arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-000000000000"]
      Condition = { StringEquals = { "kms:ViaService" = "s3.eu-west-1.amazonaws.com" } }
    }
    error_message = "Customer managed keys are usable only through S3."
  }
}

# Catalog jobs keep run records: the job role writes each profile's own records and reads its run.json (the
# conflict check against a reused Job name), and uses the records bucket's key through S3 only.
run "catalog_run_records" {
  command = plan

  variables {
    records = {
      bucket      = "physical-ai-dev-run-records-111122223333"
      kms_key_arn = "arn:aws:kms:eu-west-1:111122223333:key/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    }
    kms_key_arns = ["arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-000000000000"]
  }

  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.job.policy).Statement : s if s.Sid == "WriteOwnRunRecords"]) == {
      Sid = "WriteOwnRunRecords", Effect = "Allow", Action = ["s3:PutObject"]
      Resource = [
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/index/*/gpu-check/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/index/*/isaac-lab-ppo/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/logs/gpu-check/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/logs/isaac-lab-ppo/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/runs/gpu-check/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/runs/isaac-lab-ppo/*",
      ]
    }
    error_message = "The job role writes each profile's own run records, nothing else in the records bucket."
  }
  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.job.policy).Statement : s if s.Sid == "ReadOwnRunRecords"]) == {
      Sid = "ReadOwnRunRecords", Effect = "Allow", Action = ["s3:GetObject"]
      Resource = [
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/runs/gpu-check/*",
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/runs/isaac-lab-ppo/*",
      ]
    }
    error_message = "The job role reads only its profiles' run.json (the run wrapper's conflict check)."
  }
  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.job.policy).Statement : s if s.Sid == "UseBucketKeysThroughS3"]) == {
      Sid       = "UseBucketKeysThroughS3", Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"]
      Resource  = ["arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-000000000000", "arn:aws:kms:eu-west-1:111122223333:key/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"]
      Condition = { StringEquals = { "kms:ViaService" = "s3.eu-west-1.amazonaws.com" } }
    }
    error_message = "The records bucket's customer managed key is usable through S3 only, next to the other buckets' keys."
  }
  assert {
    condition = !anytrue([for s in jsondecode(aws_iam_role_policy.job.policy).Statement : anytrue([for a in s.Action :
    can(regex("Delete|secretsmanager:|ecr:|\\*", a))])])
    error_message = "Still no delete, no Secrets Manager, no ECR and no wildcard action."
  }
}

run "records_bucket_must_be_a_bucket_name" {
  command = plan

  variables {
    records = { bucket = "s3://not-a-bucket-name/" }
  }

  expect_failures = [var.records]
}

run "restricted_public_endpoint_is_accepted" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.37"
      access_config = [{
        authentication_mode                         = "API"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = true, public_access_cidrs = ["198.51.100.0/24"]
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  assert {
    condition     = terraform_data.contract.input == "physical-ai-dev-cosmos3"
    error_message = "A private endpoint with a public endpoint restricted to listed CIDRs is accepted."
  }
}

run "kubernetes_below_1_36_is_refused" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.35"
      access_config = [{
        authentication_mode                         = "API"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = []
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "public_only_endpoint_is_refused" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.36"
      access_config = [{
        authentication_mode                         = "API"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = false, endpoint_public_access = true, public_access_cidrs = ["198.51.100.0/24"]
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "endpoint_open_to_the_internet_is_refused" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.36"
      access_config = [{
        authentication_mode                         = "API"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = true, public_access_cidrs = ["0.0.0.0/0"]
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "config_map_authentication_is_refused" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.36"
      access_config = [{
        authentication_mode                         = "CONFIG_MAP"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16", service_ipv6_cidr = "", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = []
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "ipv6_cluster_is_refused" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.this
    values = {
      arn     = "arn:aws:eks:eu-west-1:111122223333:cluster/physical-ai-dev-cosmos3"
      version = "1.36"
      access_config = [{
        authentication_mode                         = "API"
        bootstrap_cluster_creator_admin_permissions = false
      }]
      kubernetes_network_config = [{ ip_family = "ipv6", service_ipv4_cidr = "", service_ipv6_cidr = "fd00:aaaa::/108", elastic_load_balancing = [] }]
      vpc_config = [{
        vpc_id                  = "vpc-1aaaaaaaaaaaaaaaa", cluster_security_group_id = "sg-1aaaaaaaaaaaaaaaa", control_plane_egress_mode = ""
        endpoint_private_access = true, endpoint_public_access = false, public_access_cidrs = []
        security_group_ids      = [], subnet_ids = []
      }]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "image_of_another_account_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
      }
    }
  }

  expect_failures = [terraform_data.contract]
}

run "profile_larger_than_its_pool_is_refused" {
  command = plan

  variables {
    profiles = {
      too-big = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 2
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
      }
    }
  }

  expect_failures = [terraform_data.contract]
}

run "pool_with_different_gpu_counts_is_refused" {
  command = plan

  override_data {
    target = data.aws_ec2_instance_type.pool["g7.4xlarge"]
    values = {
      gpus                    = [{ count = 2, manufacturer = "NVIDIA", memory_size = 98304, name = "RTX" }]
      default_vcpus           = 16
      memory_size             = 131072
      supported_architectures = ["x86_64"]
    }
  }

  expect_failures = [terraform_data.contract]
}

run "controller_role_of_another_account_is_refused" {
  command = plan

  variables {
    edh_controller_role_arns = ["arn:aws:iam::123456789012:role/edh-example-ControllerRole"]
  }

  expect_failures = [terraform_data.contract]
}

run "default_namespace_is_refused" {
  command = plan

  variables {
    namespace = "default"
  }

  expect_failures = [var.namespace]
}

run "system_and_osmo_namespaces_are_refused" {
  command = plan

  variables {
    namespace = "osmo-workflows"
  }

  expect_failures = [var.namespace]
}

run "project_name_edh_is_refused" {
  command = plan

  variables {
    project_name = "edh"
  }

  expect_failures = [var.project_name]
}

run "secret_like_setting_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
        allowed_env   = ["HF_TOKEN"]
      }
    }
  }

  expect_failures = [var.profiles]
}

run "reserved_setting_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
        allowed_env   = ["NVIDIA_VISIBLE_DEVICES"]
      }
    }
  }

  expect_failures = [var.profiles]
}

run "output_template_with_other_characters_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
        outputs_env   = { OUT = "{outputs.prefix}' + 'x" }
      }
    }
  }

  expect_failures = [var.profiles]
}

run "run_time_above_the_cap_is_refused" {
  command = plan

  variables {
    max_job_seconds = 86400
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 86400
        startup_s     = 600
      }
    }
  }

  expect_failures = [var.profiles]
}

# The default cap fits the longest valid profile (24 hours of run time plus 2 hours of start-up), such as the
# catalog's 24-hour GR00T fine-tune with its start-up allowance.
run "longest_valid_profile_fits_the_default_cap" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 86400
        startup_s     = 7200
      }
    }
  }

  assert {
    condition     = var.max_job_seconds == 93600
    error_message = "The default max_job_seconds fits 86400 s of run time plus 7200 s of start-up."
  }
}

run "tag_of_another_repository_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab@sha256:1111111111111111111111111111111111111111111111111111111111111111"
        tag_uri       = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/other:3.0.0"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
      }
    }
  }

  expect_failures = [var.profiles]
}

run "image_without_digest_is_refused" {
  command = plan

  variables {
    profiles = {
      gpu-check = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/isaac-lab:latest"
        gpus          = 1
        cpu           = 4
        memory_gib    = 16
        max_runtime_s = 1800
      }
    }
  }

  expect_failures = [var.profiles]
}

run "long_cluster_name_keeps_the_role_name_valid" {
  command = plan

  variables {
    cluster_name = "physical-ai-development-cosmos3-generation-cluster-for-edh-jobs"
  }

  assert {
    condition     = length(aws_iam_role.job.name) <= 64 && startswith(aws_iam_role.job.name, "pai-dev-edh-eks-") && endswith(aws_iam_role.job.name, "-job")
    error_message = "A long cluster name is replaced by a short hash in the role name."
  }
}
