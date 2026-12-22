# Offline tests of edh-on-aws/infra: mocked AWS provider, synthetic EDH discovery data, no AWS calls.
#   terraform -chdir=edh-on-aws/infra init -backend=false && terraform -chdir=edh-on-aws/infra test
# All ids are synthetic (account 111122223333, cluster edh-test1).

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
    values = { partition = "aws" }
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
    values = { names = [], values = [] }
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
}

variables {
  aws_region                    = "us-east-1"
  edh_cluster_id                = "edh-test1"
  pai_secondary_cidr            = "10.30.0.0/16"
  acknowledge_edh_vpc_lifecycle = true
  desktop_budget_limit_usd      = 500
  budget_alert_emails           = ["team@example.com"]
  write_bundle_files            = false
}

# The guardrail document is pinned: a content change must be a conscious act, because it creates a new revision
# that the one-time setup has to attach once more (OP-I1). Update this value (and the attachment fixtures below) with
# it.
# Round 1: before the CIDR is associated (OP-N1). Renders the bundle, creates no subnet.
run "round1_before_cidr_association" {
  command = plan

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_subnet.pai) == 0 && length(aws_route_table.pai) == 0 && length(aws_route.pai_default) == 0
    error_message = "No PAI subnet or route table may be planned before OP-N1."
  }
  assert {
    condition     = jsondecode(output.operator_bundle_json).schema == "pai-edh-operator-bundle/1"
    error_message = "Wrong bundle schema."
  }
  assert {
    condition     = jsondecode(output.operator_bundle_json).revision == 1
    error_message = "The first bundle has revision 1."
  }
  assert {
    condition     = output.operator_bundle_digest == "sha256:${sha256(jsonencode({ for k, v in jsondecode(output.operator_bundle_json) : k => v if !contains(["schema", "revision", "digest"], k) }))}"
    error_message = "The digest must be sha256 over the bundle body without schema, revision and digest."
  }
  assert {
    condition     = alltrue([for s in jsondecode(output.operator_bundle_json).steps : can(regex("^OP-(N|P|I|C|A)[0-9]+(\\.[0-9]+)?$", s.id))])
    error_message = "Every step id must be OP-N*, OP-P*, OP-I*, OP-C* or OP-A*."
  }
  assert {
    condition = alltrue([for s in jsondecode(output.operator_bundle_json).teardown : startswith(s.id, "OP-T")]) && alltrue([
      for s in jsondecode(output.operator_bundle_json).upgrade : startswith(s.id, "OP-U")
    ])
    error_message = "Teardown steps are OP-T*, upgrade steps OP-U*."
  }
  assert {
    condition     = length(distinct([for s in jsondecode(output.operator_bundle_json).steps : s.id])) == length(jsondecode(output.operator_bundle_json).steps)
    error_message = "Step ids must be unique."
  }
  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N1"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N1"]).cli[0] == "aws ec2 associate-vpc-cidr-block --region us-east-1 --vpc-id vpc-0e0e001 --cidr-block 10.30.0.0/16"
    error_message = "OP-N1 must be required and carry the exact association command."
  }
  assert {
    condition     = length(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N2"]).pending_inputs) == 1 && !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N2"]).required
    error_message = "OP-N2 is pending until the CIDR is associated."
  }
  assert {
    condition     = [for s in jsondecode(output.operator_bundle_json).inputs.pai_subnets : s.cidr] == ["10.30.0.0/20", "10.30.16.0/20", "10.30.32.0/20"]
    error_message = "One /20 per EDH Availability Zone, in zone order."
  }
  assert {
    condition     = jsondecode(output.operator_bundle_json).inputs.egress.nat_gateway_id_by_az["us-east-1c"] == "nat-0f00001"
    error_message = "A subnet on the main route table must still find EDH's NAT gateway."
  }
  assert {
    condition     = !output.pai_network.network_released
    error_message = "Nothing is released before the guardrail is attached."
  }
  assert {
    condition     = !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).required && length([for c in one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).cli : c if strcontains(c, "create-vpc-block-public-access-exclusion")]) == 3
    error_message = "Without chosen subnets, OP-N10 is a recommendation that lists EDH's three public subnets."
  }
  assert {
    condition     = output.cli_settings.tls_pin_command == "pai edh admin tls-pin --from-acm arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000"
    error_message = "The CLI settings must show the TLS pin command for the portal certificate."
  }
  assert {
    condition     = !can(regex("edh_[A-Za-z0-9_-]{20,}", output.operator_bundle_json)) && !can(regex("(?i)password\\s*[:=]", output.operator_bundle_markdown))
    error_message = "The bundle must not contain token-like or password material."
  }
  assert {
    condition     = length(aws_ec2_capacity_reservation.pai) == 0 && length(aws_ec2_tag.existing_reservation_protected) == 0 && length(aws_ec2_tag.existing_reservation_capacity_use) == 0 && length(terraform_data.existing_capacity_reservations) == 0
    error_message = "No capacity reservation by default, and nothing is tagged."
  }
  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).applicable && !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).requires == ["OP-I1"]
    error_message = "Without reservations the reservation simulation (OP-I1.1) is a recommendation after OP-I1."
  }
  assert {
    condition     = !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).applicable && !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).required
    error_message = "Without reservations for desktops the HPC-queue hardening (OP-C8) does not apply."
  }
  assert {
    condition     = !can(regex("(?i)openpbs|apptainer|singularity|slurm|workflow|queue pai-gpu|instance_ami|stack_id", output.operator_bundle_json))
    error_message = "The bundle has no HPC queue, OpenPBS, Apptainer or workflow step; PAI uses EDH for desktops and its container front doors only."
  }
  # The bundle is the one-time setup: no ongoing operator role. Users create their desktops on EDH's default Ubuntu
  # 24.04 stack, so nothing restricts EDH's default VDI profile, and PAI images, profiles and stacks are optional.
  assert {
    condition = alltrue([
      for s in concat(jsondecode(output.operator_bundle_json).steps, jsondecode(output.operator_bundle_json).teardown, jsondecode(output.operator_bundle_json).upgrade) :
      contains(["EDH administrator", "PAI administrator", "PAI maintainers", "Account administrator", "Account administrator (payer account)"], s.owner)
    ]) && !can(regex("(?i)EDH operator|handoff|operator token|operator root", output.operator_bundle_markdown))
    error_message = "Every step belongs to the EDH administrator, the PAI administrator, the PAI maintainers or the account administrator; the runbook describes the one-time setup, not an operator handoff."
  }
  assert {
    condition     = startswith(output.operator_bundle_markdown, "# One-time setup of EDH cluster edh-test1 for PAI physical-ai-dev\n")
    error_message = "The runbook is titled as the one-time setup."
  }
  assert {
    condition     = length([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C10"]) == 0 && !can(regex("(?i)CPU-only", output.operator_bundle_json))
    error_message = "Nothing restricts EDH's default VDI profile: users create their GPU desktops on EDH's default Ubuntu 24.04 stack."
  }
  assert {
    condition = length([
      for s in jsondecode(output.operator_bundle_json).steps : s
      if contains(["OP-C2", "OP-C7", "OP-C3.2", "OP-C4.2", "OP-C3.3", "OP-C3.4", "OP-C4.3"], s.id) && s.optional && !s.required
    ]) == 7
    error_message = "PAI desktop images, profiles and stacks are an optional speed-up (OP-C2, OP-C3.x, OP-C4.2, OP-C4.3, OP-C7)."
  }
  assert {
    condition = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C4.1"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C4.1"]).requires == ["OP-C6"] && contains(
      one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C4.1"]).ui, "Admin > Projects > pai: add EDH's default Ubuntu 24.04 (x86_64) software stack (base OS ubuntu2404)."
    )
    error_message = "The one-time setup links the desktop project to its budget and gives it EDH's default Ubuntu 24.04 stack."
  }
}

# The guardrail: deny only, keyed on pai:protected, unattached, and reserved desktops can still launch.
run "guardrail_policy" {
  command = plan

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = alltrue([for s in jsondecode(output.guardrail_policy_json).Statement : s.Effect == "Deny"])
    error_message = "The guardrail must contain Deny statements only."
  }
  assert {
    condition     = output.guardrail.revision == "788bf96c"
    error_message = "The guardrail document changed (revision ${output.guardrail.revision}). That is a new revision that OP-I1 must attach once more: review the change, then update 788bf96c in this file (twice) and regenerate tests/edh/fixtures/i4."
  }
  assert {
    condition     = startswith(output.guardrail.policy_name, "pai-edh-guardrail-physical-ai-dev-") && length(output.guardrail.revision) == 8
    error_message = "The guardrail is named pai-edh-guardrail-<prefix>-<revision>."
  }
  assert {
    condition     = strcontains(output.guardrail.policy_arn, ":policy/physical-ai/pai-edh-guardrail-")
    error_message = "The guardrail lives under the project's IAM path."
  }
  assert {
    condition = length([
      for s in jsondecode(output.guardrail_policy_json).Statement : s
      if contains(flatten([s.Action]), "ec2:RunInstances") && !contains(["arn:aws:ec2:*:111122223333:subnet/*", "arn:aws:ec2:*:111122223333:capacity-reservation/*"], s.Resource)
    ]) == 0
    error_message = "RunInstances may be denied only on pai:protected subnets and on pai:protected reservations, never on every resource."
  }
  assert {
    condition = one([
      for s in jsondecode(output.guardrail_policy_json).Statement : s
      if s.Resource == "arn:aws:ec2:*:111122223333:capacity-reservation/*"
    ]).Condition.StringNotEquals["aws:ResourceTag/pai:capacity-use"] == "edh-desktops"
    error_message = "Reservations tagged pai:capacity-use=edh-desktops stay usable for reserved desktops."
  }
  # The launch denial for reservations: both conditions, so only pai:protected reservations that are not for
  # desktops are denied (IAM treats a missing pai:capacity-use key as "not equal", so untagged ones stay denied).
  assert {
    condition = jsonencode(one([
      for s in jsondecode(output.guardrail_policy_json).Statement : s if s.Sid == "DenyLaunchIntoPaiReservations"
      ])) == jsonencode({
      Sid      = "DenyLaunchIntoPaiReservations"
      Effect   = "Deny"
      Action   = "ec2:RunInstances"
      Resource = "arn:aws:ec2:*:111122223333:capacity-reservation/*"
      Condition = {
        StringEquals    = { "aws:ResourceTag/pai:protected" = "true" }
        StringNotEquals = { "aws:ResourceTag/pai:capacity-use" = "edh-desktops" }
      }
    })
    error_message = "DenyLaunchIntoPaiReservations denies RunInstances into pai:protected reservations unless they are tagged pai:capacity-use=edh-desktops."
  }
  # Cancel, modify and tag denials stay for every pai:protected reservation, desktop reservations included: the
  # statement that carries them has no exemption.
  assert {
    condition = length([
      for s in jsondecode(output.guardrail_policy_json).Statement : s
      if s.Resource == "*" && length(setsubtract(["ec2:Cancel*", "ec2:Modify*", "ec2:CreateTags", "ec2:Delete*"], flatten([s.Action]))) == 0 &&
      jsonencode(s.Condition) == jsonencode({ StringEquals = { "aws:ResourceTag/pai:protected" = "true" } })
    ]) == 1
    error_message = "Cancelling, modifying and re-tagging pai:protected resources (reservations included) must be denied without exemption."
  }
  assert {
    condition = length([
      for s in jsondecode(output.guardrail_policy_json).Statement : s
      if try(s.Condition["ForAnyValue:StringEquals"]["aws:TagKeys"], []) == ["pai:protected"] && contains(s.Action, "ec2:DeleteTags")
    ]) == 1
    error_message = "EDH roles must not add or remove the pai:protected tag key."
  }
  assert {
    condition = length([
      for s in jsondecode(output.guardrail_policy_json).Statement : s
      if contains(flatten([s.Action]), "ec2:Terminate*") && s.Condition.StringEquals["aws:ResourceTag/pai:protected"] == "true"
    ]) == 1
    error_message = "Terminating pai:protected resources must be denied."
  }
  assert {
    condition     = length(aws_iam_policy.guardrail) == 1
    error_message = "Exactly one guardrail revision without retained revisions."
  }
  assert {
    condition     = [for a in jsondecode(output.operator_tfvars_json).policy_attachments : a.role_name] == ["edh-test1-ControllerRole-TEST", "edh-test1-DcvPlacementRole"]
    error_message = "OP-I1 attaches the guardrail to the controller role (required) and the discovered placement role (recommended)."
  }
}

# Containers on desktops (OP-I3): a PAI-owned, read-only ECR policy, rendered from ../containers/ecr-pull-policy.json
# and attached to EDH's desktop role by the one-time setup (never by PAI).
run "desktop_containers" {
  command = plan

  variables {
    enable_desktop_containers = true
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = jsondecode(aws_iam_policy.desktop_ecr_read[0].policy) == jsondecode(
      replace(replace(replace(replace(file("${path.module}/../containers/ecr-pull-policy.json"), "<partition>", "aws"),
    "<region>", "us-east-1"), "<account-id>", "111122223333"), "<repository-prefix>", "physical-ai"))
    error_message = "The ECR policy is containers/ecr-pull-policy.json, rendered for the account, Region and prefix."
  }
  assert {
    condition = length([
      for s in jsondecode(aws_iam_policy.desktop_ecr_read[0].policy).Statement : s
      if s.Resource == "*" && flatten([s.Action]) != ["ecr:GetAuthorizationToken"]
    ]) == 0
    error_message = "Only ecr:GetAuthorizationToken (no resource-level form) may use Resource *."
  }
  assert {
    condition     = one([for a in jsondecode(output.operator_tfvars_json).policy_attachments : a if a.step_id == "OP-I3"]).role_name == "edh-test1-VdiNodeRole-TEST"
    error_message = "OP-I3 attaches the ECR policy to EDH's desktop role."
  }
  assert {
    condition     = startswith(output.desktop_ecr_policy.policy_arn, "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-desktop-ecr-read-edh-test1-")
    error_message = "The ECR policy is a PAI policy under the project's IAM path (the operator root accepts only those)."
  }
  assert {
    condition = length([
      for c in one([for s in jsondecode(output.operator_bundle_json).teardown : s if s.id == "OP-T2"]).cli : c
      if strcontains(c, "edh-test1-VdiNodeRole-TEST") && strcontains(c, "detach-role-policy")
    ]) == 1
    error_message = "The teardown (OP-T2) detaches the ECR policy again."
  }
}

run "retained_revision_is_kept" {
  command = plan

  variables {
    retained_guardrail_revisions = ["0badc0de"]
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_iam_policy.guardrail) == 2 && contains(keys(aws_iam_policy.guardrail), "0badc0de")
    error_message = "A retained revision stays while an EDH role may carry it."
  }
  assert {
    condition     = jsondecode(output.operator_tfvars_json).policy_attachments[0].superseded_policy_arns == ["arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0badc0de"]
    error_message = "The bundle names the superseded revision to detach."
  }
}

# Round 2: the CIDR is associated, the guardrail is not attached yet. PAI creates its private subnets and
# route tables, but does not release them.
run "round2_subnets_without_release" {
  command = apply

  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block = "10.20.0.0/16"
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-0a2", cidr_block = "10.30.0.0/16", state = "associated" },
      ]
      tags = { Name = "edh-test1-VPC" }
    }
  }

  expect_failures = [check.op_i1_guardrail_attached, check.network_release, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_subnet.pai) == 3 && alltrue([for s in aws_subnet.pai : !s.map_public_ip_on_launch && s.tags["pai:protected"] == "true"])
    error_message = "Three private, pai:protected PAI subnets."
  }
  assert {
    condition     = alltrue([for k, s in aws_subnet.pai : s.vpc_id == "vpc-0e0e001" && startswith(s.cidr_block, "10.30.")])
    error_message = "PAI subnets live in the EDH VPC, inside the secondary CIDR."
  }
  assert {
    condition     = alltrue([for s in aws_subnet.pai : !contains([for k in keys(s.tags) : startswith(k, "edh:")], true)])
    error_message = "PAI subnets never carry an edh: tag key."
  }
  assert {
    condition     = alltrue([for r in aws_route.pai_default : r.destination_cidr_block == "0.0.0.0/0" && r.nat_gateway_id == "nat-0f00001" && r.gateway_id == null])
    error_message = "The only default route goes to EDH's NAT gateway; there is no internet-gateway route."
  }
  assert {
    condition     = length(aws_ssm_parameter.network_release) == 0
    error_message = "The network is not released before the guardrail is attached."
  }
}

# Round 3: the current guardrail revision is attached (OP-I1); the network release is written.
run "round3_release_after_guardrail" {
  command = apply

  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block = "10.20.0.0/16"
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-0a2", cidr_block = "10.30.0.0/16", state = "associated" },
      ]
      tags = { Name = "edh-test1-VPC" }
    }
  }
  override_data {
    target = data.aws_iam_role_policy_attachments.edh_controller
    values = { attached_policies = [{ policy_arn = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c", policy_name = "pai-edh-guardrail-physical-ai-dev-788bf96c" }] }
  }

  expect_failures = [check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_ssm_parameter.network_release) == 1
    error_message = "The network release is written once the guardrail is attached."
  }
  assert {
    condition     = jsondecode(aws_ssm_parameter.network_release[0].value).vpc_id == "vpc-0e0e001" && length(jsondecode(aws_ssm_parameter.network_release[0].value).private_subnet_ids) == 3
    error_message = "The release names the EDH VPC and the three PAI subnets."
  }
}

# Reserved desktops: a targeted reservation created here and one the PAI administrator created, both tagged for
# desktops; the CLI settings; the simulation step and the HPC-queue hardening that only reservations need.
run "reserved_capacity" {
  command = apply

  variables {
    capacity_reservations = {
      desktops = { instance_type = "g6e.4xlarge", availability_zone = "us-east-1b", instance_count = 2, end_date = "2027-06-30T18:00:00Z" }
    }
    existing_capacity_reservation_ids = ["cr-0aaa001"]
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = aws_ec2_capacity_reservation.pai["desktops"].instance_match_criteria == "targeted" && aws_ec2_capacity_reservation.pai["desktops"].tags["pai:protected"] == "true" && aws_ec2_capacity_reservation.pai["desktops"].tags["pai:capacity-use"] == "edh-desktops"
    error_message = "Reservations created here are targeted and tagged pai:protected=true and pai:capacity-use=edh-desktops."
  }
  assert {
    condition     = keys(aws_ec2_tag.existing_reservation_protected) == ["cr-0aaa001"] && aws_ec2_tag.existing_reservation_protected["cr-0aaa001"].resource_id == "cr-0aaa001" && aws_ec2_tag.existing_reservation_protected["cr-0aaa001"].key == "pai:protected" && aws_ec2_tag.existing_reservation_protected["cr-0aaa001"].value == "true"
    error_message = "A listed existing reservation gets pai:protected=true."
  }
  assert {
    condition     = keys(aws_ec2_tag.existing_reservation_capacity_use) == ["cr-0aaa001"] && aws_ec2_tag.existing_reservation_capacity_use["cr-0aaa001"].resource_id == "cr-0aaa001" && aws_ec2_tag.existing_reservation_capacity_use["cr-0aaa001"].key == "pai:capacity-use" && aws_ec2_tag.existing_reservation_capacity_use["cr-0aaa001"].value == "edh-desktops"
    error_message = "A listed existing reservation gets pai:capacity-use=edh-desktops."
  }
  assert {
    # The guardrail's exemption and the reservations' tag can never drift apart.
    condition = one([
      for s in jsondecode(output.guardrail_policy_json).Statement : s if s.Sid == "DenyLaunchIntoPaiReservations"
    ]).Condition.StringNotEquals["aws:ResourceTag/pai:capacity-use"] == aws_ec2_tag.existing_reservation_capacity_use["cr-0aaa001"].value && alltrue([for r in output.capacity_reservations : jsonencode(r.tags) == jsonencode({ "pai:protected" = "true", "pai:capacity-use" = "edh-desktops" })])
    error_message = "The guardrail exempts exactly the tag that the desktop reservations carry."
  }
  assert {
    condition     = output.reserved_desktop_settings["desktops"].subnetId == "subnet-0b00001" && output.reserved_desktop_settings["desktops"].endsAt == "2027-06-30T18:00:00Z"
    error_message = "The reserved settings name an EDH private subnet in the reservation's zone and its end."
  }
  assert {
    condition     = contains(tolist(aws_budgets_budget.desktops.cost_filter)[0].values, "user:pai:capacity-use$edh-desktops")
    error_message = "The desktop budget includes the reservation's charges."
  }
  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).owner == "PAI administrator" && length(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).cli) == 0
    error_message = "With reservations, the reservation simulation (OP-I1.1) is required; it changes nothing."
  }
  assert {
    # Environment-agnostic: role, partition, Region and account come from discovery, nothing is hard-coded.
    condition = [for c in one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).verify.commands : split("  # expect: ", c)[1]] == [
      "explicitDeny (a pai:protected reservation without the desktop tag)", "allowed (a reservation for desktops)", "explicitDeny for each"
      ] && alltrue([for c in one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).verify.commands :
        startswith(c, "aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST ") &&
        strcontains(c, "--resource-arns 'arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*'") &&
        strcontains(c, "ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string")
    ])
    error_message = "OP-I1.1 simulates the discovered controller role against a reservation of this account and Region."
  }
  assert {
    condition     = [for c in one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).verify.commands : strcontains(c, "ContextKeyName=aws:ResourceTag/pai:capacity-use,ContextKeyValues=edh-desktops,ContextKeyType=string")] == [false, true, true] && strcontains(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).verify.commands[0], "--action-names ec2:RunInstances ") && strcontains(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-I1.1"]).verify.commands[2], "--action-names ec2:CancelCapacityReservation ec2:ModifyCapacityReservation ec2:CreateTags ec2:DeleteTags ")
    error_message = "OP-I1.1 simulates the launch without and with the desktop tag, and the reservation changes with it."
  }
  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).applicable && !one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).optional && strcontains(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]).ui[0], "capacity_reservation_id") && !can(regex("instance_ami|stack_id|subnet_id", jsonencode(one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-C8"]))))
    error_message = "OP-C8 is optional hardening that restricts only capacity_reservation_id on HPC queues of other users."
  }
}

run "peered_topology" {
  command = apply

  variables {
    edh_topology       = "peered"
    pai_secondary_cidr = null
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.pai_foundation
    values = { names = ["/physical-ai/vpc-id"], values = ["vpc-0f0f001"] }
  }
  override_data {
    target = data.aws_vpc.pai
    values = { cidr_block_associations = [{ association_id = "vpc-cidr-assoc-0b1", cidr_block = "10.1.0.0/16", state = "associated" }] }
  }

  expect_failures = [check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.peered_request_accepted]

  assert {
    condition     = length(aws_subnet.pai) == 0 && length(aws_vpc_peering_connection.edh) == 1 && !aws_vpc_peering_connection.edh[0].auto_accept
    error_message = "peered: no PAI subnet in the EDH VPC, and a peering request that PAI never accepts."
  }
  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-P2"]).cli == ["aws ec2 create-route --region us-east-1 --route-table-id rtb-0a00001 --destination-cidr-block 10.1.0.0/16 --vpc-peering-connection-id ${aws_vpc_peering_connection.edh[0].id}", "aws ec2 create-route --region us-east-1 --route-table-id rtb-0b00001 --destination-cidr-block 10.1.0.0/16 --vpc-peering-connection-id ${aws_vpc_peering_connection.edh[0].id}", "aws ec2 create-route --region us-east-1 --route-table-id rtb-0e00009 --destination-cidr-block 10.1.0.0/16 --vpc-peering-connection-id ${aws_vpc_peering_connection.edh[0].id}"]
    error_message = "OP-P2 routes the Foundation VPC CIDR from every EDH private route table."
  }
}

run "bpa_exclusion_step" {
  command = plan

  variables {
    vpc_bpa_subnet_exclusions = { "subnet-0d00001" = "allow-bidirectional" }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).required && one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).owner == "EDH administrator" && strcontains(join("\n", one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).cli), "create-vpc-block-public-access-exclusion --region us-east-1 --subnet-id subnet-0d00001 --internet-gateway-exclusion-mode allow-bidirectional")
    error_message = "OP-N10 renders the subnet-level exclusion for the chosen public subnet, for the EDH administrator."
  }
  assert {
    condition     = length([for c in one([for s in jsondecode(output.operator_bundle_json).steps : s if s.id == "OP-N10"]).cli : c if strcontains(c, "create-vpc-block-public-access-exclusion")]) == 1
    error_message = "Only the chosen subnet is excluded."
  }
}

# --- Refusals ---

run "refuses_bpa_exclusion_of_a_non_edh_public_subnet" {
  command = plan
  variables {
    vpc_bpa_subnet_exclusions = { "subnet-0a00001" = "allow-bidirectional" }
  }
  expect_failures = [terraform_data.network_inputs, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_overlapping_secondary_cidr" {
  command = plan
  variables {
    pai_secondary_cidr = "10.20.128.0/17"
  }
  expect_failures = [terraform_data.network_inputs, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.op_n9_pai_cidr_not_in_edh_trust_lists]
}

run "refuses_blocked_secondary_cidr" {
  command = plan
  variables {
    pai_secondary_cidr = "10.1.0.0/16"
  }
  expect_failures = [terraform_data.network_inputs, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_edh_vpc_without_secondary_cidr" {
  command = plan
  variables {
    pai_secondary_cidr = null
  }
  expect_failures = [terraform_data.network_inputs, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_wide_client_cidr" {
  command = plan
  variables {
    edh_clients_prefix_list_entries = [{ cidr = "0.0.0.0/0", description = "everyone" }]
  }
  expect_failures = [var.edh_clients_prefix_list_entries, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_unfinished_edh_install" {
  command = plan
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_root
    values = { names = ["/edh/edh-test1/cdk_completed"], values = ["false"] }
  }
  expect_failures = [terraform_data.edh_contract, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_reservation_outside_edh_zones" {
  command = plan
  variables {
    capacity_reservations = {
      desktops = { instance_type = "g6e.4xlarge", availability_zone = "us-east-1d" }
    }
  }
  expect_failures = [aws_ec2_capacity_reservation.pai, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_subnets_in_edh_created_vpc_without_acknowledgement" {
  command = plan
  variables {
    acknowledge_edh_vpc_lifecycle = false
  }
  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block = "10.20.0.0/16"
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-0a2", cidr_block = "10.30.0.0/16", state = "associated" },
      ]
      tags = { Name = "edh-test1-VPC" }
    }
  }
  expect_failures = [aws_subnet.pai, check.op_n2_pai_subnets_lifecycle, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.network_release]
}

run "refuses_subnet_without_edh_nat_path" {
  command = plan
  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block = "10.20.0.0/16"
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-0a2", cidr_block = "10.30.0.0/16", state = "associated" },
      ]
      tags = { Name = "edh-test1-VPC" }
    }
  }
  override_data {
    target = data.aws_route_table.edh_private["rtb-0b00001"]
    values = { routes = [] }
  }
  expect_failures = [aws_route.pai_default, check.op_i1_guardrail_attached, check.op_c1_portal_certificate, check.network_release]
}

run "warns_when_an_edh_trust_list_contains_the_pai_cidr" {
  command = plan
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_vpc_trust["pl-0a00001"]
    values = { id = "pl-0a00001", name = "edh-test1-VPC-IP_V4", entries = [{ cidr = "10.0.0.0/8", description = "wide" }] }
  }
  expect_failures = [check.op_n9_pai_cidr_not_in_edh_trust_lists, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_to_tag_a_reservation_that_edh_created" {
  command = plan
  variables {
    existing_capacity_reservation_ids = ["cr-0eee001"]
  }
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = {
      resource_tag_mapping_list = [{
        resource_arn       = "arn:aws:ec2:us-east-1:111122223333:capacity-reservation/cr-0eee001"
        tags               = { "edh:ClusterId" = "edh-test1", "edh:SessionUuid" = "s-0001", Name = "edh-test1-dcv-odcr-s0001" }
        compliance_details = []
      }]
    }
  }
  expect_failures = [terraform_data.existing_capacity_reservations, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_a_reservation_designated_for_another_use" {
  command = plan
  variables {
    existing_capacity_reservation_ids = ["cr-0aaa001"]
  }
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = {
      resource_tag_mapping_list = [{
        resource_arn       = "arn:aws:ec2:us-east-1:111122223333:capacity-reservation/cr-0aaa001"
        tags               = { "pai:protected" = "true", "pai:capacity-use" = "training" }
        compliance_details = []
      }]
    }
  }
  expect_failures = [terraform_data.existing_capacity_reservations, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "tags_a_reservation_the_pai_administrator_tagged_in_part" {
  command = plan
  variables {
    existing_capacity_reservation_ids = ["cr-0aaa001"]
  }
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = {
      resource_tag_mapping_list = [{
        resource_arn       = "arn:aws:ec2:us-east-1:111122223333:capacity-reservation/cr-0aaa001"
        tags               = { "pai:protected" = "true", Name = "pai-desktops" }
        compliance_details = []
      }]
    }
  }
  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_ec2_tag.existing_reservation_protected) == 1 && length(aws_ec2_tag.existing_reservation_capacity_use) == 1
    error_message = "A PAI-owned reservation that already carries pai:protected gets both tags under Terraform's management."
  }
}

# The sample bundle that tests/edh/test_bundle.py reads (tests/edh/fixtures/i4/): rendered here and compared byte
# for byte, so the Python checks always run against what this root renders. After a change of the bundle,
# regenerate the three files as tests/edh/fixtures/i4/README.md shows. Last on purpose: it starts from the state of
# peered_topology, the last apply above, and creates every resource that the overrides below name.
run "sample_bundle_fixture" {
  command = apply

  variables {
    capacity_reservations = {
      desktops = { instance_type = "g6e.4xlarge", availability_zone = "us-east-1b", instance_count = 1, end_date = "2027-06-30T18:00:00Z" }
    }
    existing_capacity_reservation_ids = ["cr-0aaa001"]
    enable_batch_front_door           = true
    catalog_lock_path                 = "tests/fixtures/job-catalog.lock.json"
    catalog_enabled                   = []
    batch_allowed_users               = ["alice", "bob"]
    batch_front_door_queues = {
      gpu = { compute_environment_arns = ["arn:aws:batch:us-east-1:111122223333:compute-environment/physical-ai-dev-rl-compute"] }
    }
    edh_clients_prefix_list_entries = [{ cidr = "203.0.113.0/24", description = "Build runners" }]
    vpc_bpa_subnet_exclusions       = { "subnet-0d00001" = "allow-bidirectional" }
    stack_ami_ids                   = { candidate = "ami-0bbb001" }
    enable_desktop_containers       = true
  }

  override_data {
    target = data.aws_vpc.edh
    values = {
      cidr_block = "10.20.0.0/16"
      cidr_block_associations = [
        { association_id = "vpc-cidr-assoc-0a1", cidr_block = "10.20.0.0/16", state = "associated" },
        { association_id = "vpc-cidr-assoc-0a2", cidr_block = "10.30.0.0/16", state = "associated" },
      ]
      tags = { Name = "edh-test1-VPC" }
    }
  }
  override_resource {
    target = aws_subnet.pai["us-east-1a"]
    values = { id = "subnet-0f10001" }
  }
  override_resource {
    target = aws_subnet.pai["us-east-1b"]
    values = { id = "subnet-0f10002" }
  }
  override_resource {
    target = aws_subnet.pai["us-east-1c"]
    values = { id = "subnet-0f10003" }
  }
  override_resource {
    target = aws_route_table.pai["us-east-1a"]
    values = { id = "rtb-0f10001" }
  }
  override_resource {
    target = aws_route_table.pai["us-east-1b"]
    values = { id = "rtb-0f10002" }
  }
  override_resource {
    target = aws_route_table.pai["us-east-1c"]
    values = { id = "rtb-0f10003" }
  }
  override_resource {
    target = aws_ec2_capacity_reservation.pai["desktops"]
    values = { id = "cr-0aaa002" }
  }
  override_resource {
    target = aws_batch_job_queue.batch_front_door["gpu"]
    values = { arn = "arn:aws:batch:us-east-1:111122223333:job-queue/pai-dev-gpu" }
  }
  override_resource {
    target = aws_iam_policy.batch_front_door_submit
    values = { arn = "arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f" }
  }

  expect_failures = [check.op_i1_guardrail_attached, check.network_release, check.op_c1_portal_certificate, check.op_n8_clients_prefix_list]

  assert {
    condition     = output.operator_bundle_json == file("${path.module}/../../tests/edh/fixtures/i4/sample-operator-bundle.json")
    error_message = "tests/edh/fixtures/i4/sample-operator-bundle.json is not what this root renders: regenerate the fixtures (tests/edh/fixtures/i4/README.md)."
  }
  assert {
    condition     = output.operator_bundle_markdown == file("${path.module}/../../tests/edh/fixtures/i4/sample-operator-runbook.md")
    error_message = "tests/edh/fixtures/i4/sample-operator-runbook.md is not what this root renders: regenerate the fixtures (tests/edh/fixtures/i4/README.md)."
  }
  assert {
    condition     = output.operator_tfvars_json == file("${path.module}/../../tests/edh/fixtures/i4/sample-operator.tfvars.json")
    error_message = "tests/edh/fixtures/i4/sample-operator.tfvars.json is not what this root renders: regenerate the fixtures (tests/edh/fixtures/i4/README.md)."
  }
}
