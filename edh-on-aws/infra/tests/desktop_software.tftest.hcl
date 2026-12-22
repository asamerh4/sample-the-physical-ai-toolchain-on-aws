# Offline tests of the PAI desktop software (desktop_software*.tf): mocked AWS provider, synthetic EDH discovery
# data, no AWS calls. The documents are the renderer's example output, so render them first:
#   python3 -I edh-on-aws/desktop/render.py --example      # writes edh-on-aws/desktop/build/ (git-ignored)
#   terraform -chdir=edh-on-aws/infra init -backend=false
#   terraform -chdir=edh-on-aws/infra test -filter=tests/desktop_software.tftest.hcl
# These runs check what this root makes of the rendered output (private Command documents, names, tags, the rules
# of the privilege boundary), the settings parameter, both policies in both scopes, the switches and the refusals.
# How the renderer computes revisions is tested with the renderer (edh-on-aws/desktop).
# All ids are synthetic (account 111122223333); the cluster is edh-example, the cluster of the renderer's example
# site file. The mock block is the one of bundle.tftest.hcl for that cluster, plus the partition's DNS suffix.

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_partition.current
    values = { partition = "aws", dns_suffix = "amazonaws.com" }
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
    values = { names = ["/edh/edh-example/cdk_completed"], values = ["true"] }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_configuration
    values = {
      names = [
        "/edh/edh-example/configuration/AWSAccountId",
        "/edh/edh-example/configuration/Region",
        "/edh/edh-example/configuration/ClusterId",
        "/edh/edh-example/configuration/Version",
        "/edh/edh-example/configuration/VpcId",
        "/edh/edh-example/configuration/PrivateSubnets",
        "/edh/edh-example/configuration/PublicSubnets",
        "/edh/edh-example/configuration/ControllerIAMRole",
        "/edh/edh-example/configuration/ControllerIAMRoleArn",
        "/edh/edh-example/configuration/VdiNodeIAMRole",
        "/edh/edh-example/configuration/VdiNodeSecurityGroup",
        "/edh/edh-example/configuration/LoadBalancerDNSName",
        "/edh/edh-example/configuration/LoadBalancerArn",
        "/edh/edh-example/configuration/CustomAMIMap",
        "/edh/edh-example/configuration/NestedVirtLauncherLambda",
      ]
      values = [
        "111122223333",
        "us-east-1",
        "edh-example",
        "26.11.0",
        "vpc-0e0e001",
        "['subnet-0a00001', 'subnet-0b00001', 'subnet-0c00001']",
        "['subnet-0d00001', 'subnet-0d00002', 'subnet-0d00003']",
        "edh-example-ControllerRole-TEST",
        "arn:aws:iam::111122223333:role/edh-example-ControllerRole-TEST",
        "edh-example-VdiNodeRole-TEST",
        "sg-0aaa001",
        "edh-example-viewer-1.us-east-1.elb.amazonaws.com",
        "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/edh-example-viewer/0",
        "{'x86_64': {'ubuntu2404': 'ami-0123abc', 'amazonlinux2023': ''}}",
        "arn:aws:lambda:us-east-1:111122223333:function:edh-example-NestedVirtLauncher",
      ]
    }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_dcv
    values = { names = ["/edh/edh-example/dcv/high_scale_enabled"], values = ["true"] }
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
      tags                    = { Name = "edh-example-VPC" }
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
    values = { id = "pl-0a00001", name = "edh-example-VPC-IP_V4", entries = [{ cidr = "10.20.0.0/16", description = "VPC" }] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_lists.edh_clients
    values = { ids = ["pl-0b00001"] }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.edh_clients
    values = { id = "pl-0b00001", name = "edh-example-Clients-IP_V4", max_entries = 16, entries = [{ cidr = "198.51.100.0/24", description = "office" }] }
  }
  override_data {
    target = data.aws_iam_role_policy_attachments.edh_controller
    values = { attached_policies = [] }
  }
  override_data {
    target = data.aws_iam_roles.edh_capacity
    values = { names = ["edh-example-DcvPlacementRole"], arns = ["arn:aws:iam::111122223333:role/edh-example-DcvPlacementRole"] }
  }
  # Tags of the reservations listed in existing_capacity_reservation_ids: none yet (an untagged reservation).
  override_data {
    target = data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations
    values = { resource_tag_mapping_list = [] }
  }
}

variables {
  aws_region                    = "us-east-1"
  edh_cluster_id                = "edh-example"
  pai_secondary_cidr            = "10.30.0.0/16"
  acknowledge_edh_vpc_lifecycle = true
  desktop_budget_limit_usd      = 500
  budget_alert_emails           = ["team@example.com"]
  write_bundle_files            = false
  enable_desktop_software       = true
}

# --- Defaults: cluster scope, every deny on, documents private ---

run "cluster_scope_defaults" {
  command = plan

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  # Documents: exactly the user documents of the rendered output, private Command documents for EC2 instances.
  assert {
    condition = sort(keys(aws_ssm_document.desktop)) == sort(jsondecode(file("${path.module}/../desktop/build/manifest.json")).user_documents) && alltrue([
      for k in ["setup", "status", "cancel", "logs"] : contains(keys(aws_ssm_document.desktop), k)
    ])
    error_message = "Every user document of the rendered output (setup, status, cancel and logs among them), and no image document, is created by default."
  }
  assert {
    condition = alltrue([
      for k, d in aws_ssm_document.desktop :
      d.name == "physical-ai-dev-edh-edh-example-desktop-${k}" && d.content == file("${path.module}/../desktop/build/documents/${k}.json")
    ])
    error_message = "Document names are <prefix>-edh-<cluster_id>-desktop-<key>, and the content is the rendered file, byte for byte."
  }
  assert {
    condition = alltrue([
      for d in values(aws_ssm_document.desktop) :
      d.document_type == "Command" && d.document_format == "JSON" && d.target_type == "/AWS::EC2::Instance" &&
      d.permissions == null && d.version_name == null
    ])
    error_message = "Documents are private Command documents in JSON for EC2 instances, without version_name."
  }
  assert {
    condition = alltrue([
      for k, d in aws_ssm_document.desktop :
      d.tags["Component"] == "edh-desktop-software" && d.tags["pai:managed-by"] == "edh-on-aws/infra" &&
      d.tags["pai:revision"] == jsondecode(file("${path.module}/../desktop/build/manifest.json")).documents[k].doc_rev &&
      d.tags["pai:doc-kind"] == jsondecode(file("${path.module}/../desktop/build/manifest.json")).documents[k].kind &&
      d.tags["pai:release"] == tostring(jsondecode(file("${path.module}/../desktop/build/manifest.json")).release)
    ])
    error_message = "Documents carry the component, owner, kind, revision and release tags of the manifest."
  }

  # Rendered content: the rules that keep the documents a safe privilege boundary.
  assert {
    condition = alltrue([
      for d in values(aws_ssm_document.desktop) :
      jsondecode(d.content).schemaVersion == "2.2" && length(jsondecode(d.content).mainSteps) > 0 && alltrue([
        for s in jsondecode(d.content).mainSteps :
        s.action == "aws:runShellScript" && jsonencode(s.precondition) == jsonencode({ StringEquals = ["platformType", "Linux"] }) &&
        startswith(s.inputs.runCommand[0], "#!/bin/bash\n")
      ])
    ])
    error_message = "Every document is schema 2.2, and every step is an aws:runShellScript bash script with the Linux precondition."
  }
  assert {
    condition = alltrue(flatten([
      for d in values(aws_ssm_document.desktop) : [
        for n, p in try(jsondecode(d.content).parameters, {}) :
        p.type == "String" && p.interpolationType == "ENV_VAR" &&
        (can(regex("^\\^.*\\$$", p.allowedPattern)) || length(try(p.allowedValues, [])) > 0)
      ]
    ]))
    error_message = "Every parameter is an ENV_VAR string with an anchored pattern or a value list."
  }
  assert {
    condition = alltrue(flatten([
      for d in values(aws_ssm_document.desktop) : [
        for n, p in try(jsondecode(d.content).parameters, {}) : !can(regex("\\(\\?[=!<]|\\\\[1-9]", try(p.allowedPattern, "")))
      ]
    ]))
    error_message = "Parameter patterns must be RE2-safe (no look-arounds, no back-references): SSM Agent checks them with Go regexp."
  }
  assert {
    condition     = alltrue([for d in values(aws_ssm_document.desktop) : length(base64encode(d.content)) <= 81920 && !strcontains(d.content, "{{")])
    error_message = "Documents stay within 61,440 bytes and never use {{ }} substitution."
  }
  assert {
    condition     = alltrue([for d in values(aws_ssm_document.desktop) : strcontains(jsondecode(d.content).description, d.tags["pai:revision"])])
    error_message = "The description carries the document revision."
  }
  assert {
    condition     = alltrue([for d in values(aws_ssm_document.desktop) : !contains(keys(try(jsondecode(d.content).parameters, {})), "AllowReboot")])
    error_message = "User documents never take AllowReboot."
  }

  # Log group and settings parameter.
  assert {
    condition = (
      aws_cloudwatch_log_group.desktop_software[0].name == "/aws/ssm/physical-ai-dev-edh-edh-example-desktop" &&
      aws_cloudwatch_log_group.desktop_software[0].retention_in_days == 90 && aws_cloudwatch_log_group.desktop_software[0].kms_key_id == null
    )
    error_message = "The log group is /aws/ssm/<prefix>-edh-<cluster_id>-desktop with 90 days of retention."
  }
  assert {
    condition = (
      aws_ssm_parameter.desktop_software[0].name == "/physical-ai/edh/desktop-software" &&
      aws_ssm_parameter.desktop_software[0].type == "String" && aws_ssm_parameter.desktop_software[0].tier == "Standard"
    )
    error_message = "The settings parameter is the String /<project_name>/edh/desktop-software."
  }
  assert {
    condition = (
      local.dsw_settings.schema == "pai.edh.desktop-software/1" && local.dsw_settings.cluster_id == "edh-example" &&
      local.dsw_settings.region == "us-east-1" && local.dsw_settings.log_group == "/aws/ssm/physical-ai-dev-edh-edh-example-desktop" &&
      local.dsw_settings.scope == "cluster" && local.dsw_settings.user_policy == "pai-dev-edh-edh-example-desktop-user" &&
      local.dsw_settings.release == jsondecode(file("${path.module}/../desktop/build/manifest.json")).release &&
      local.dsw_settings.min_release == local.dsw_settings.release &&
      local.dsw_settings.setup_revision == jsondecode(file("${path.module}/../desktop/build/manifest.json")).setup_revision &&
      local.dsw_settings.setup_revision == aws_ssm_document.desktop["setup"].tags["pai:revision"] &&
      local.dsw_settings.pai_cli_commit == jsondecode(file("${path.module}/../desktop/build/manifest.json")).pai_cli_commit &&
      sort(keys(local.dsw_settings.documents)) == sort(concat(keys(aws_ssm_document.desktop), ["runtime"])) &&
      local.dsw_settings.documents["runtime"].kind == "library" &&
      local.dsw_settings.addons == sort([for k in keys(aws_ssm_document.desktop) : trimprefix(k, "addon-") if startswith(k, "addon-")]) &&
      local.dsw_settings.run_command_reads && !local.dsw_settings.cancel_command && local.dsw_settings.other_documents_denied
    )
    error_message = "The settings parameter holds the schema, cluster, release and an equal floor, setup revision, pai commit, log group, scope, documents and add-ons."
  }

  # User policy: the operation and the resource are both gated.
  assert {
    condition     = aws_iam_policy.desktop_user[0].name == "pai-dev-edh-edh-example-desktop-user" && aws_iam_policy.desktop_user[0].path == "/physical-ai/"
    error_message = "The user policy is pai-<environment>-edh-<cluster_id>-desktop-user under the project's IAM path."
  }
  assert {
    condition = [
      for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s.Sid
      if s.Effect == "Allow" && contains(flatten([s.Action]), "ssm:SendCommand")
    ] == ["RunPaiDesktopDocuments", "OnlyDesktopsOfThisCluster"]
    error_message = "Exactly two statements allow ssm:SendCommand: the PAI documents and the cluster's desktops."
  }
  assert {
    condition = one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "RunPaiDesktopDocuments"]).Resource == [
      for k in sort(keys(aws_ssm_document.desktop)) : "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-${k}"
    ]
    error_message = "SendCommand is allowed with the exact ARNs of the user documents only (no wildcard, no AWS-* document)."
  }
  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "OnlyDesktopsOfThisCluster"]).Resource == "arn:aws:ec2:us-east-1:111122223333:instance/*" &&
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "OnlyDesktopsOfThisCluster"]).Condition) == jsonencode({
        StringEquals = { "ssm:resourceTag/edh:ClusterId" = "edh-example", "ssm:resourceTag/edh:NodeType" = "dcv_node" }
      })
    )
    error_message = "The instance grant needs StringEquals on EDH's cluster and node-type tags, nothing else, in cluster scope."
  }
  assert {
    condition = length([
      for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s
      if anytrue([for a in flatten([s.Action]) : a == "*" || endswith(a, ":*") || a == "iam:PassRole"])
    ]) == 0
    error_message = "No action wildcard and no iam:PassRole."
  }
  assert {
    condition = length([
      for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s
      if s.Effect == "Allow" && anytrue([for a in flatten([s.Action]) : contains(["ssm:StartSession", "ssm:CancelCommand"], a) || startswith(a, "ec2-instance-connect:")])
    ]) == 0
    error_message = "No shell access and no ssm:CancelCommand by default."
  }
  assert {
    condition     = [for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s.Sid if contains(flatten([try(s.Resource, [])]), "*")] == ["ReadRunState", "NoChangesToEdhTags"]
    error_message = "Resource * appears only for the Run Command reads (no resource types) and the edh:* tag deny."
  }
  assert {
    condition = [for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s.Sid if s.Effect == "Deny"] == [
      "NoOtherDocuments", "NoShellSessionsOnClusterNodes", "NoChangesToEdhTags", "NoChangesToPaiDesktopSoftware",
    ]
    error_message = "Every deny is on by default."
  }
  assert {
    condition = (
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoOtherDocuments"]).Action) == jsonencode("ssm:SendCommand") &&
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoOtherDocuments"]).NotResource == [
        "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-*",
        "arn:aws:ec2:*:111122223333:instance/*",
        "arn:aws:ssm:*:111122223333:managed-instance/*",
      ]
    )
    error_message = "NoOtherDocuments denies SendCommand with every document, bucket or other resource outside this root's documents and the instances."
  }
  assert {
    condition = (
      sort(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoShellSessionsOnClusterNodes"]).Action) == sort([
        "ec2-instance-connect:SendSSHPublicKey", "ec2-instance-connect:SendSerialConsoleSSHPublicKey", "ssm:StartSession",
      ]) &&
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoShellSessionsOnClusterNodes"]).Condition) == jsonencode({
        StringEquals = { "aws:ResourceTag/edh:ClusterId" = "edh-example" }
      })
    )
    error_message = "Session Manager and EC2 Instance Connect are denied on every node of the cluster."
  }
  assert {
    condition = (
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoChangesToEdhTags"]).Condition) == jsonencode({
        "ForAnyValue:StringLike" = { "aws:TagKeys" = ["edh:*"] }
      }) &&
      contains(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoChangesToPaiDesktopSoftware"]).Action, "ssm:UpdateDocument*") &&
      contains(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "NoChangesToPaiDesktopSoftware"]).Resource, "arn:aws:ssm:us-east-1:111122223333:parameter/physical-ai/edh/desktop-software")
    )
    error_message = "Nobody re-tags edh:* keys, and the documents, their default version and the settings parameter stay the PAI deployer's."
  }
  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "ReadPaiDesktopSettings"]).Resource == "arn:aws:ssm:us-east-1:111122223333:parameter/physical-ai/edh/desktop-software" &&
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "ReadInstallLogStreams"]).Resource == "arn:aws:logs:us-east-1:111122223333:log-group:/aws/ssm/physical-ai-dev-edh-edh-example-desktop:log-stream:*" &&
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "ReadPaiDocuments"]).Resource == "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-*"
    )
    error_message = "The reads name the settings parameter, the PAI log group and this root's documents."
  }
  assert {
    condition     = length(aws_iam_policy.desktop_user[0].policy) <= 6144
    error_message = "The user policy fits IAM's managed-policy size."
  }

  # Desktop read policy: read-only, non-secret, revisioned.
  assert {
    condition     = length(aws_iam_policy.desktop_software_read) == 1 && one(values(aws_iam_policy.desktop_software_read)).name == output.desktop_software.read_policy.name
    error_message = "One current revision of the desktop read policy."
  }
  assert {
    condition = can(regex("^pai-dev-edh-edh-example-desktop-read-[0-9a-f]{8}$", output.desktop_software.read_policy.name)) && (
      output.desktop_software.read_policy.arn == "arn:aws:iam::111122223333:policy/physical-ai/${output.desktop_software.read_policy.name}"
    ) && output.desktop_software.read_policy.attach_to_role == "edh-example-VdiNodeRole-TEST"
    error_message = "The read policy is revision-named under the project's IAM path, for EDH's desktop role."
  }
  assert {
    condition = jsonencode(jsondecode(one(values(aws_iam_policy.desktop_software_read)).policy).Statement) == jsonencode([
      { Sid = "ReadPaiDesktopSettings", Effect = "Allow", Action = "ssm:GetParameter", Resource = "arn:aws:ssm:us-east-1:111122223333:parameter/physical-ai/edh/desktop-software" },
      { Sid = "ReadPaiDesktopRuntime", Effect = "Allow", Action = "ssm:GetDocument", Resource = "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-runtime" },
    ])
    error_message = "By default the desktop read policy only reads the settings parameter and the runtime library."
  }

  # The runtime library: its own document, read by the documents with the desktop role, never sent.
  assert {
    condition = (
      length(aws_ssm_document.desktop_library) == 1 &&
      aws_ssm_document.desktop_library[0].name == "physical-ai-dev-edh-edh-example-desktop-runtime" &&
      aws_ssm_document.desktop_library[0].tags["pai:doc-kind"] == "library" && !contains(keys(aws_ssm_document.desktop), "runtime")
    )
    error_message = "The runtime library is one document of its own, not one of the documents users send."
  }
  assert {
    condition = !contains(flatten([
      for st in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : flatten([try(st.Resource, [])]) if st.Effect == "Allow" && contains(flatten([st.Action]), "ssm:SendCommand")
    ]), "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-runtime")
    error_message = "Nobody may send the runtime library."
  }
}

# --- Owner scope ---

run "owner_scope_from_the_principal_tag" {
  command = plan

  variables {
    desktop_owner_principal_tag = "edh_user"
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = output.desktop_software.scope == "owner" && local.dsw_settings.scope == "owner"
    error_message = "A configured principal tag selects the owner scope when the scope is not set."
  }
  assert {
    condition = jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "OnlyOwnDesktopsOfThisCluster"]).Condition) == jsonencode({
      ArnLike = { "aws:PrincipalArn" = ["arn:aws:iam::111122223333:role/aws-reserved/sso.amazonaws.com/*"] }
      StringEquals = {
        "ssm:resourceTag/edh:ClusterId" = "edh-example"
        "ssm:resourceTag/edh:JobOwner"  = "$${aws:PrincipalTag/edh_user}"
        "ssm:resourceTag/edh:NodeType"  = "dcv_node"
      }
    })
    error_message = "Owner scope: EDH's owner tag must equal the caller's principal tag, for IAM Identity Center roles only (fails closed without the tag)."
  }
  assert {
    condition = [
      for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s.Sid
      if s.Effect == "Allow" && contains(flatten([s.Action]), "ssm:SendCommand")
    ] == ["RunPaiDesktopDocuments", "OnlyOwnDesktopsOfThisCluster"]
    error_message = "Owner scope replaces the cluster grant and adds no companion statement by default."
  }
}

run "owner_scope_with_federation_roles_and_the_companion" {
  command = plan

  variables {
    desktop_software_scope               = "owner"
    desktop_owner_principal_tag          = "edh_user"
    desktop_owner_principal_arn_patterns = ["arn:aws:iam::111122223333:role/federation/pai-users-*"]
    desktop_user_policy_options          = { via_aws_service_companion = true }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "OnlyOwnDesktopsOfThisCluster"]).Condition.ArnLike) == jsonencode({
      "aws:PrincipalArn" = ["arn:aws:iam::111122223333:role/federation/pai-users-*"]
    })
    error_message = "The owner tag is trusted from the listed principals only."
  }
  assert {
    condition = (
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "RunPaiDesktopDocumentsViaAwsServices"]).Resource ==
      one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "RunPaiDesktopDocuments"]).Resource &&
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "RunPaiDesktopDocumentsViaAwsServices"]).Condition) == jsonencode({ Bool = { "aws:ViaAWSService" = "true" } })
    )
    error_message = "The companion covers the PAI documents only."
  }
  assert {
    condition = [
      for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s.Sid
      if s.Effect == "Allow" && anytrue([for r in flatten([try(s.Resource, [])]) : strcontains(r, ":instance/")])
    ] == ["OnlyOwnDesktopsOfThisCluster"]
    error_message = "Only the owner-scoped statement allows anything on instances."
  }
}

run "explicit_cluster_scope_wins_over_the_tag" {
  command = plan

  variables {
    desktop_software_scope      = "cluster"
    desktop_owner_principal_tag = "edh_user"
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = output.desktop_software.scope == "cluster" && !strcontains(aws_iam_policy.desktop_user[0].policy, "JobOwner") && (
      length([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "OnlyDesktopsOfThisCluster"]) == 1
    )
    error_message = "An explicit cluster scope keeps the cluster grant."
  }
}

run "refuses_owner_scope_without_a_principal_tag" {
  command = plan

  variables {
    desktop_software_scope = "owner"
  }

  expect_failures = [var.desktop_software_scope, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

# --- Options ---

run "options_switched_off_and_on" {
  command = plan

  variables {
    desktop_user_policy_options = {
      deny_non_pai_documents        = false
      deny_start_session            = false
      deny_edh_tag_changes          = false
      deny_desktop_software_changes = false
      allow_run_command_reads       = false
      allow_cancel_command          = true
    }
  }

  expect_failures = [
    check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate,
    check.desktop_software_other_documents_denied,
  ]

  assert {
    condition     = length([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Effect == "Deny"]) == 0
    error_message = "Each deny can be switched off (with a warning for NoOtherDocuments)."
  }
  assert {
    condition = length([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "ReadRunState"]) == 0 && (
      jsonencode(one([for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : s if s.Sid == "CancelUndeliveredCommands"])) ==
      jsonencode({ Sid = "CancelUndeliveredCommands", Effect = "Allow", Action = "ssm:CancelCommand", Resource = "*" })
    )
    error_message = "allow_run_command_reads = false drops the unscopable reads; allow_cancel_command adds CancelCommand."
  }
  assert {
    condition     = !local.dsw_settings.run_command_reads && local.dsw_settings.cancel_command && !local.dsw_settings.other_documents_denied
    error_message = "The settings parameter tells the CLI which reads and cancels it may use, and the doctor that NoOtherDocuments is off."
  }
}

run "read_policy_with_log_groups" {
  command = plan

  variables {
    desktop_read_describe_log_groups = true
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = jsonencode(jsondecode(one(values(aws_iam_policy.desktop_software_read)).policy).Statement) == jsonencode([
      { Sid = "ReadPaiDesktopSettings", Effect = "Allow", Action = "ssm:GetParameter", Resource = "arn:aws:ssm:us-east-1:111122223333:parameter/physical-ai/edh/desktop-software" },
      { Sid = "ReadPaiDesktopRuntime", Effect = "Allow", Action = "ssm:GetDocument", Resource = "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-runtime" },
      { Sid = "DescribeLogGroupsForCommandOutput", Effect = "Allow", Action = "logs:DescribeLogGroups", Resource = "*" },
    ])
    error_message = "DescribeLogGroups is in the read policy only on request."
  }
  assert {
    condition = length([
      for s in jsondecode(one(values(aws_iam_policy.desktop_software_read)).policy).Statement : s
      if anytrue([for a in flatten([s.Action]) : can(regex("^(ssm:SendCommand|ssm:StartSession|secretsmanager:|kms:|iam:)|:(Put|Create|Delete|Update|Modify|Attach|Tag)", a))])
    ]) == 0
    error_message = "The shared desktop role never gets SendCommand, sessions, secrets, keys, IAM or any write."
  }
  assert {
    condition     = output.desktop_software.read_policy.revision != run.cluster_scope_defaults.desktop_software.read_policy.revision
    error_message = "A content change is a new revision of the read policy."
  }
}

# The documents name the mirror they read (the site file); the read policy must grant exactly that object, so a
# mirror that the rendered documents do not use is refused. (The example render has no mirror.)
run "refuses_a_mirror_the_documents_do_not_use" {
  command = plan

  variables {
    isaacsim_archive_mirror_s3_uri = "s3://example-pai-artifacts/isaac-sim/isaac-sim-standalone-linux-x86_64.zip"
  }

  expect_failures = [terraform_data.desktop_documents, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

# The same for a private fork's pai CLI source archive (site file pai_cli.artifact_s3_uri): the read policy grants
# exactly the archive the documents read, so an archive the rendered documents do not use is refused.
run "refuses_a_pai_cli_archive_the_documents_do_not_use" {
  command = plan

  variables {
    pai_cli_artifact_s3_uri = "s3://example-pai-artifacts/pai-cli/pai-cli-0123456789abcdef0123456789abcdef01234567.tar.gz"
  }

  expect_failures = [terraform_data.desktop_documents, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "image_documents_on_request" {
  command = plan

  variables {
    enable_desktop_image_documents = true
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = sort(keys(aws_ssm_document.desktop)) == sort([for k in keys(jsondecode(file("${path.module}/../desktop/build/manifest.json")).documents) : k if k != "runtime"])
    error_message = "With enable_desktop_image_documents every rendered document is created (the runtime library as its own resource)."
  }

  # The image policy for PAI maintainers (`pai edh image bake`): PAI documents on bake desktops only, private
  # pai:protected AMIs, never image sharing, deregistration, instance control, PassRole or shells.
  assert {
    condition = length(aws_iam_policy.desktop_image) == 1 && aws_iam_policy.desktop_image[0].name == "pai-dev-edh-edh-example-desktop-image" && (
      one([for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st if st.Sid == "RunPaiImageDocuments"]).Resource == [
        for k in ["addon-docker", "addon-ros2", "image-generalize", "image-prepare", "setup"] : "arn:aws:ssm:us-east-1:111122223333:document/physical-ai-dev-edh-edh-example-desktop-${k}"
      ]
    )
    error_message = "The image policy sends the setup, the image documents and the add-ons that hold no user's data."
  }
  assert {
    condition = (
      one([for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st if st.Sid == "OnlyBakeDesktopsOfThisCluster"]).Condition.StringEquals["ssm:resourceTag/edh:JobProject"] == "pai-image-bake" &&
      one([for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st if st.Sid == "ImageOfBakeDesktopsOnly"]).Condition.StringEquals["ec2:ResourceTag/edh:ClusterId"] == "edh-example" &&
      one([for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st if st.Sid == "NewImagesArePaiProtected"]).Condition.StringEquals["aws:RequestTag/pai:protected"] == "true" &&
      one([for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st if st.Sid == "NoOtherDocuments"]).Effect == "Deny"
    )
    error_message = "Bakes reach desktops of the bake project only, and every new image is pai:protected."
  }
  assert {
    condition = length([
      for st in jsondecode(aws_iam_policy.desktop_image[0].policy).Statement : st
      if st.Effect == "Allow" && anytrue([for a in flatten([st.Action]) : can(regex("^(ec2:(ModifyImageAttribute|DeregisterImage|RunInstances|StopInstances|StartInstances|TerminateInstances|ModifySnapshotAttribute)|iam:|ssm:StartSession|secretsmanager:|kms:)", a))])
    ]) == 0
    error_message = "The image policy never shares or deregisters images, controls instances, passes roles or opens shells."
  }
  assert {
    condition = alltrue([
      for k, d in aws_ssm_document.desktop : d.tags["pai:doc-kind"] != "image" || !contains(flatten([
        for s in jsondecode(aws_iam_policy.desktop_user[0].policy).Statement : flatten([try(s.Resource, [])]) if s.Effect == "Allow" && contains(flatten([s.Action]), "ssm:SendCommand")
      ]), "arn:aws:ssm:us-east-1:111122223333:document/${d.name}")
    ])
    error_message = "The user policy never allows sending an image document."
  }
  assert {
    condition     = alltrue([for d in values(aws_ssm_document.desktop) : startswith(d.name, "physical-ai-dev-edh-edh-example-desktop-")])
    error_message = "Image documents use the same name prefix, so NoOtherDocuments leaves them to a maintainer's own grant."
  }
}

run "retained_read_revision_is_kept" {
  command = plan

  variables {
    retained_desktop_read_revisions = ["0badc0de"]
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition     = length(aws_iam_policy.desktop_software_read) == 2 && contains(keys(aws_iam_policy.desktop_software_read), "0badc0de")
    error_message = "A retained revision stays while EDH's desktop role may carry it."
  }
  assert {
    condition     = output.desktop_software.read_policy.superseded_policy_arns == ["arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-edh-example-desktop-read-0badc0de"]
    error_message = "The output names the superseded revision to detach."
  }
}

# --- Refusals ---

run "disabled_creates_nothing" {
  command = plan

  variables {
    enable_desktop_software = false
    desktop_documents_dir   = "./tests/no-rendered-documents-here"
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = (
      length(aws_ssm_document.desktop) == 0 && length(aws_cloudwatch_log_group.desktop_software) == 0 &&
      length(aws_ssm_parameter.desktop_software) == 0 && length(aws_iam_policy.desktop_user) == 0 &&
      length(aws_iam_policy.desktop_software_read) == 0 && length(terraform_data.desktop_documents) == 0 &&
      length(aws_ssm_document.desktop_library) == 0 && length(aws_iam_policy.desktop_image) == 0 &&
      output.desktop_software == null
    )
    error_message = "enable_desktop_software = false creates nothing and needs no rendered documents."
  }
}

run "refuses_without_rendered_documents" {
  command = plan

  variables {
    desktop_documents_dir = "./tests/no-rendered-documents-here"
  }

  expect_failures = [terraform_data.desktop_documents, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_documents_rendered_for_another_project" {
  command = plan

  variables {
    # The documents read /physical-ai/edh/desktop-software; this root would write /other-project/edh/desktop-software.
    project_name = "other-project"
  }

  expect_failures = [terraform_data.desktop_documents, check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]
}

run "refuses_a_release_floor_above_the_release" {
  command = plan

  variables {
    desktop_software_min_release = 999
  }

  expect_failures = [
    terraform_data.desktop_documents, check.desktop_software_release_floor,
    check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate,
  ]
}

# A validation that refers to another variable is skipped while that variable is invalid, so the variables these
# rules refer to stay valid here.
run "refuses_unsafe_values" {
  command = plan

  variables {
    desktop_owner_principal_arn_patterns = ["arn:aws:iam::111122223333:role/*"]
    desktop_owner_principal_tag          = "aws:username"
    desktop_software_log_kms_key_arn     = "arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-000000000000"
    desktop_software_log_retention_days  = 10
    desktop_software_min_release         = 0
    isaacsim_archive_mirror_s3_uri       = "s3://example-pai-artifacts/isaac-sim/*"
    pai_cli_artifact_s3_uri              = "s3://example-pai-artifacts/pai-cli/*"
    retained_desktop_read_revisions      = ["previous"]
  }

  expect_failures = [
    var.desktop_owner_principal_arn_patterns, var.desktop_owner_principal_tag, var.desktop_software_log_kms_key_arn,
    var.desktop_software_log_retention_days, var.desktop_software_min_release, var.isaacsim_archive_mirror_s3_uri,
    var.pai_cli_artifact_s3_uri, var.retained_desktop_read_revisions,
    check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate,
  ]
}

# --- Long names stay within the SSM and IAM limits ---

run "longest_names_fit" {
  command = plan

  # The documents are rendered for the example's names (the site file's document_prefix), so a longer environment
  # is accounted for arithmetically: "staging-env-0001" is 13 characters longer than "dev".
  variables {
    desktop_owner_principal_tag = "edh_user"
    desktop_user_policy_options = { via_aws_service_companion = true }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    # The longest project name (31 characters), environment (+13) and cluster id (15) add 20, 13 and 4 characters.
    condition     = alltrue([for d in values(aws_ssm_document.desktop) : length(d.name) + 37 <= 128]) && length(aws_iam_policy.desktop_user[0].name) + 37 <= 128
    error_message = "Document and policy names stay within 128 characters for the longest project name, environment and cluster id."
  }
  assert {
    # The largest user policy (owner scope with the companion) must still fit IAM's 6,144 characters with the longest
    # project name (+20 per occurrence), environment (+13), cluster id (+4), Region name (+5 over us-east-1) and
    # partition (aws-us-gov, +7).
    condition = (
      length(aws_iam_policy.desktop_user[0].policy) +
      20 * length(regexall("physical-ai", aws_iam_policy.desktop_user[0].policy)) +
      13 * length(regexall("-dev-", aws_iam_policy.desktop_user[0].policy)) +
      4 * length(regexall("edh-example", aws_iam_policy.desktop_user[0].policy)) +
      5 * length(regexall("us-east-1", aws_iam_policy.desktop_user[0].policy)) +
      7 * length(regexall("arn:aws:", aws_iam_policy.desktop_user[0].policy))
    ) <= 6144
    error_message = "The largest user policy would not fit IAM's 6,144 characters for the longest names, Region and partition."
  }
}

# --- Apply: versions reach the settings parameter ---

run "apply_records_the_document_versions" {
  command = apply

  override_resource {
    target = aws_ssm_document.desktop
    values = { default_version = "4", latest_version = "4" }
  }
  override_resource {
    target = aws_ssm_document.desktop_library
    values = { default_version = "2", latest_version = "2" }
  }

  expect_failures = [check.op_n1_cidr_associated, check.op_i1_guardrail_attached, check.op_c1_portal_certificate]

  assert {
    condition = alltrue([
      for k, d in jsondecode(aws_ssm_parameter.desktop_software[0].insecure_value).documents :
      d.name == "physical-ai-dev-edh-edh-example-desktop-${k}" && (k == "runtime" ? (
        d.version == "2" && d.kind == "library" && d.revision == aws_ssm_document.desktop_library[0].tags["pai:revision"]
      ) : (d.version == "4" && d.revision == aws_ssm_document.desktop[k].tags["pai:revision"]))
    ]) && sort(keys(jsondecode(aws_ssm_parameter.desktop_software[0].insecure_value).documents)) == sort(concat(keys(aws_ssm_document.desktop), ["runtime"]))
    error_message = "The settings parameter records each document's name, default version and revision, the runtime library's too."
  }
  assert {
    condition = sort(keys(jsondecode(aws_ssm_parameter.desktop_software[0].insecure_value))) == sort([
      "addons", "cancel_command", "cluster_id", "documents", "image_bake_project", "log_group", "min_release", "other_documents_denied",
      "pai_cli_commit", "region", "release", "run_command_reads", "schema", "scope", "setup_revision", "tools", "user_policy",
    ])
    error_message = "The settings parameter holds exactly the documented, non-secret keys."
  }
  assert {
    condition     = alltrue([for k, d in output.desktop_software.documents : d.default_version == "4" && d.latest_version == "4"])
    error_message = "The output shows the default and latest version of every document."
  }
}
