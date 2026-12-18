# Offline tests of the run-records bucket and its read policy in edh-on-aws/infra. Mocked AWS provider, no AWS
# calls.
#   terraform -chdir=edh-on-aws/infra init -backend=false && terraform -chdir=edh-on-aws/infra test
# The EDH discovery mocks are those of bundle.tftest.hcl (account 111122223333, cluster edh-test1).

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_partition.current
    values = { partition = "aws" }
  }
  override_data {
    target = data.aws_caller_identity.batch_front_door
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_partition.batch_front_door
    values = { partition = "aws", dns_suffix = "amazonaws.com" }
  }
  override_data {
    target = data.aws_region.batch_front_door
    values = { region = "us-east-1" }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_root
    values = { names = ["/edh/edh-test1/cdk_completed"], values = ["true"] }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_configuration
    values = {
      names = [
        "/edh/edh-test1/configuration/AWSAccountId",
        "/edh/edh-test1/configuration/Region",
        "/edh/edh-test1/configuration/ClusterId",
        "/edh/edh-test1/configuration/Version",
        "/edh/edh-test1/configuration/VpcId",
        "/edh/edh-test1/configuration/PrivateSubnets",
        "/edh/edh-test1/configuration/PublicSubnets",
        "/edh/edh-test1/configuration/ControllerIAMRole",
        "/edh/edh-test1/configuration/ControllerIAMRoleArn",
        "/edh/edh-test1/configuration/VdiNodeIAMRole",
        "/edh/edh-test1/configuration/VdiNodeSecurityGroup",
        "/edh/edh-test1/configuration/LoadBalancerDNSName",
        "/edh/edh-test1/configuration/LoadBalancerArn",
        "/edh/edh-test1/configuration/CustomAMIMap",
        "/edh/edh-test1/configuration/NestedVirtLauncherLambda",
      ]
      values = [
        "111122223333",
        "us-east-1",
        "edh-test1",
        "26.11.0",
        "vpc-0e0e001",
        "['subnet-0a00001', 'subnet-0b00001', 'subnet-0c00001']",
        "['subnet-0d00001', 'subnet-0d00002', 'subnet-0d00003']",
        "edh-test1-ControllerRole-TEST",
        "arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST",
        "edh-test1-VdiNodeRole-TEST",
        "sg-0aaa001",
        "edh-test1-viewer-1.us-east-1.elb.amazonaws.com",
        "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/edh-test1-viewer/0",
        "{'x86_64': {'ubuntu2404': 'ami-0123abc', 'amazonlinux2023': ''}}",
        "arn:aws:lambda:us-east-1:111122223333:function:edh-test1-NestedVirtLauncher",
      ]
    }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_dcv
    values = { names = ["/edh/edh-test1/dcv/high_scale_enabled"], values = ["true"] }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_foundation
    values = {
      names  = ["/physical-ai/checkpoints-bucket", "/physical-ai/datasets-bucket", "/physical-ai/models-bucket"]
      values = ["physical-ai-dev-checkpoints-111122223333", "physical-ai-dev-datasets-111122223333", "physical-ai-dev-models-111122223333"]
    }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_edh
    values = { names = [], values = [] }
  }
  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block              = "10.20.0.0/16"
      cidr_block_associations = [{ association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" }]
      tags                    = { Name = "edh-test1-VPC" }
    }
  }
  override_data {
    target = data.aws_availability_zones.available
    values = {
      names    = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d"]
      zone_ids = ["use1-az1", "use1-az2", "use1-az4", "use1-az6"]
    }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0a00001"]
    values = { id = "subnet-0a00001", availability_zone = "us-east-1a" }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0b00001"]
    values = { id = "subnet-0b00001", availability_zone = "us-east-1b" }
  }
  override_data {
    target = data.aws_subnet.edh_private["subnet-0c00001"]
    values = { id = "subnet-0c00001", availability_zone = "us-east-1c" }
  }
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0a00001"]
    values = { ids = ["rtb-0a00001"] }
  }
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0b00001"]
    values = { ids = ["rtb-0b00001"] }
  }
  # The third EDH private subnet has no explicit association: it uses the VPC's main route table.
  override_data {
    target = data.aws_route_tables.edh_private_explicit["subnet-0c00001"]
    values = { ids = [] }
  }
  override_data {
    target = data.aws_route_tables.edh_main
    values = { ids = ["rtb-0e00009"] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0a00001"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0b00001"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0e00009"]
    values = { routes = [{ cidr_block = "0.0.0.0/0", nat_gateway_id = "nat-0f00001" }] }
  }
  override_data {
    target = data.aws_lb_listener.edh_https
    values = { certificate_arn = "arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000" }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_lists.edh_vpc_trust
    values = { ids = ["pl-0a00001"] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_vpc_trust["pl-0a00001"]
    values = { id = "pl-0a00001", name = "edh-test1-VPC-IP_V4", entries = [{ cidr = "10.20.0.0/16", description = "VPC" }] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_lists.edh_clients
    values = { ids = ["pl-0b00001"] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_clients
    values = { id = "pl-0b00001", name = "edh-test1-Clients-IP_V4", max_entries = 16, entries = [{ cidr = "198.51.100.0/24", description = "office" }] }
  }
  override_data {
    target = data.aws_iam_role_policy_attachments.edh_controller
    values = { attached_policies = [] }
  }
  override_data {
    target = data.aws_iam_roles.edh_capacity
    values = { names = ["edh-test1-DcvPlacementRole"], arns = ["arn:aws:iam::111122223333:role/edh-test1-DcvPlacementRole"] }
  }
  # Tags of the reservations listed in existing_capacity_reservation_ids: none yet (an untagged reservation).
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = { resource_tag_mapping_list = [] }
  }
  # Published PAI Batch components: none unless a run overrides this.
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_batch
    values = { names = [], values = [] }
  }
  # EC2's description of the instance types that the fit checks read (synthetic values).
  override_data {
    target = data.aws_ec2_instance_type.catalog["g6e.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 131072
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 46068, name = "L40S" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["g6.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 65536
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 22888, name = "L4" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["p4d.24xlarge"]
    values = {
      default_vcpus           = 96
      memory_size             = 1179648
      supported_architectures = ["x86_64"]
      gpus                    = [{ count = 8, manufacturer = "NVIDIA", memory_size = 40960, name = "A100" }]
    }
  }
  override_data {
    target = data.aws_ec2_instance_type.catalog["g5g.4xlarge"]
    values = {
      default_vcpus           = 16
      memory_size             = 32768
      supported_architectures = ["arm64"]
      gpus                    = [{ count = 1, manufacturer = "NVIDIA", memory_size = 15360, name = "T4g" }]
    }
  }
}

variables {
  aws_region                    = "us-east-1"
  edh_cluster_id                = "edh-test1"
  pai_secondary_cidr            = "10.30.0.0/16"
  acknowledge_edh_vpc_lifecycle = true
  desktop_budget_limit_usd      = 500
  budget_alert_emails           = ["team@example.com"]
  write_bundle_files            = false

  # The job catalog without the Batch front door (for example for an EKS front door alone).
  enable_job_catalog = true
  catalog_lock_path  = "tests/fixtures/job-catalog.lock.json"
  catalog_images = {
    isaac-lab = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      contract = "v1"
    }
    gr00t-training-n17 = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/gr00t-training@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      contract = "v1"
    }
    arena-g1-velocity = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
      contract = "v1"
    }
    arena-base = {
      uri      = "111122223333.dkr.ecr.us-east-1.amazonaws.com/physical-ai/isaac-lab@sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
      contract = "none"
    }
  }
}

run "records_bucket" {
  command = plan

  # GR00T N1.7 hints only; without the front door, missing queues are not reported.
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]

  assert {
    condition     = aws_s3_bucket.run_records[0].bucket == "physical-ai-dev-run-records-111122223333" && !aws_s3_bucket.run_records[0].force_destroy && aws_s3_bucket.run_records[0].tags["pai:protected"] == "true"
    error_message = "The records bucket is <project>-<env>-run-records-<account>, never force-destroyed."
  }
  assert {
    condition = (
      aws_s3_bucket_public_access_block.run_records[0].block_public_acls && aws_s3_bucket_public_access_block.run_records[0].block_public_policy &&
      aws_s3_bucket_public_access_block.run_records[0].ignore_public_acls && aws_s3_bucket_public_access_block.run_records[0].restrict_public_buckets &&
      aws_s3_bucket_ownership_controls.run_records[0].rule[0].object_ownership == "BucketOwnerEnforced"
    )
    error_message = "All four Block Public Access settings, and ACLs off."
  }
  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.run_records[0].rule).apply_server_side_encryption_by_default[0].sse_algorithm == "AES256"
    error_message = "SSE-S3 by default."
  }
  assert {
    condition = (
      one([for r in aws_s3_bucket_lifecycle_configuration.run_records[0].rule : r if r.id == "expire-run-logs"]).filter[0].prefix == "v1/logs/" &&
      one([for r in aws_s3_bucket_lifecycle_configuration.run_records[0].rule : r if r.id == "expire-run-logs"]).expiration[0].days == 90 &&
      one([for r in aws_s3_bucket_lifecycle_configuration.run_records[0].rule : r if r.id == "abort-incomplete-uploads"]).abort_incomplete_multipart_upload[0].days_after_initiation == 7
    )
    error_message = "Only the logs expire (after catalog_run_log_retention_days); incomplete uploads are aborted."
  }
  assert {
    condition = (
      alltrue([for s in jsondecode(aws_s3_bucket_policy.run_records[0].policy).Statement : s.Effect == "Deny"]) &&
      one([for s in jsondecode(aws_s3_bucket_policy.run_records[0].policy).Statement : s if s.Sid == "DenyInsecureTransport"]).Condition.Bool["aws:SecureTransport"] == "false"
    )
    error_message = "The bucket policy only denies: no Allow statement, and requests without TLS are refused."
  }
  assert {
    condition = (
      one([for s in jsondecode(aws_s3_bucket_policy.run_records[0].policy).Statement : s if s.Sid == "DenyRecordWritesByOtherPrincipals"]).Action == "s3:PutObject" &&
      one([for s in jsondecode(aws_s3_bucket_policy.run_records[0].policy).Statement : s if s.Sid == "DenyRecordWritesByOtherPrincipals"]).Resource == "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/*" &&
      one([for s in jsondecode(aws_s3_bucket_policy.run_records[0].policy).Statement : s if s.Sid == "DenyRecordWritesByOtherPrincipals"]).Condition.ArnNotLike["aws:PrincipalArn"] == [
        "arn:aws:iam::111122223333:role/physical-ai/pai-dev-job-*",
        "arn:aws:iam::111122223333:role/*pai-dev-edh-eks-*-job",
      ]
    )
    error_message = "Only the catalog job roles (and an EKS front door's job role) may write records."
  }
  assert {
    condition = (
      aws_iam_policy.runs_read[0].name == "pai-dev-edh-runs-read" && aws_iam_policy.runs_read[0].path == "/physical-ai/" &&
      toset(flatten([for s in jsondecode(aws_iam_policy.runs_read[0].policy).Statement : [s.Action]])) == toset(["s3:ListBucket", "s3:GetObject"]) &&
      one([for s in jsondecode(aws_iam_policy.runs_read[0].policy).Statement : s if s.Sid == "ReadRunRecordsAndOutputs"]).Resource == [
        "arn:aws:s3:::physical-ai-dev-run-records-111122223333/v1/*",
        "arn:aws:s3:::physical-ai-dev-checkpoints-111122223333/edh-runs/*",
        "arn:aws:s3:::physical-ai-dev-models-111122223333/edh-runs/*",
      ] &&
      output.runs_read_policy_arn == "arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-runs-read"
    )
    error_message = "The read policy only lists and reads the records and the edh-runs/ outputs; it is created unattached."
  }
  assert {
    condition = (
      length(aws_batch_job_queue.batch_front_door) == 0 && length(aws_batch_job_definition.catalog) == 0 &&
      aws_ssm_parameter.job_catalog[0].name == "/physical-ai/edh/job-catalog" &&
      jsondecode(nonsensitive(aws_ssm_parameter.job_catalog[0].value)).batch == null &&
      jsondecode(nonsensitive(aws_ssm_parameter.job_catalog[0].value)).records_uri == "s3://physical-ai-dev-run-records-111122223333/v1" &&
      jsondecode(nonsensitive(aws_ssm_parameter.job_catalog[0].value)).scopes == { datasets = { bucket = "physical-ai-dev-datasets-111122223333", prefix = "groot-data/" } }
    )
    error_message = "Without the front door the catalog is published for other front doors, with the resolved read scopes."
  }
}

run "records_with_a_customer_managed_key" {
  command = plan

  variables {
    catalog_records_kms_key_arn = "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000"
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.catalog_hints, check.catalog_input_defaults]

  assert {
    condition = (
      one(aws_s3_bucket_server_side_encryption_configuration.run_records[0].rule).apply_server_side_encryption_by_default[0].sse_algorithm == "aws:kms" &&
      one(aws_s3_bucket_server_side_encryption_configuration.run_records[0].rule).apply_server_side_encryption_by_default[0].kms_master_key_id == "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000" &&
      one(aws_s3_bucket_server_side_encryption_configuration.run_records[0].rule).bucket_key_enabled
    )
    error_message = "With a customer-managed key the bucket uses SSE-KMS with the bucket key."
  }
  assert {
    condition     = one([for s in jsondecode(aws_iam_policy.runs_read[0].policy).Statement : s if s.Sid == "DecryptRunRecordsAndOutputs"]).Condition.StringEquals["kms:ViaService"] == "s3.us-east-1.amazonaws.com"
    error_message = "Readers may decrypt only through S3."
  }
}

run "nothing_without_the_catalog" {
  command = plan

  variables {
    enable_job_catalog = false
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_s3_bucket.run_records) == 0 && length(aws_iam_policy.runs_read) == 0 && length(aws_ssm_parameter.job_catalog) == 0 && length(aws_ssm_parameter.job_catalog_entry) == 0 && length(terraform_data.catalog_lock) == 0
    error_message = "Without the front door and without enable_job_catalog, the catalog creates nothing."
  }
}

# /<project_name>/edh/... must never land in EDH's own /edh/ tree.
run "refuses_the_edh_tree" {
  command = plan

  variables {
    project_name    = "edh"
    catalog_enabled = []
  }

  # The variable's own validation refuses it (the SSM resources also carry a precondition).
  expect_failures = [var.project_name, check.op_n1_cidr_associated, check.op_c1_portal_certificate]
}
