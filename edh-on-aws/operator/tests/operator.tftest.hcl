# Offline tests of edh-on-aws/operator, the AWS steps of the one-time setup (mocked AWS provider, synthetic ids, no
# AWS calls).

mock_provider "aws" {
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_ssm_parameters_by_path.edh_configuration
    values = {
      names  = ["/edh/edh-test1/configuration/AWSAccountId", "/edh/edh-test1/configuration/VpcId"]
      values = ["111122223333", "vpc-0e0e001"]
    }
  }
  override_data {
    target = data.aws_iam_role.target
    values = { name = "edh-test1-ControllerRole-TEST" }
  }
  override_data {
    target = data.aws_iam_policy.pai
    values = { policy = "{\"Version\": \"2012-10-17\", \"Statement\": [{\"Effect\": \"Deny\", \"Action\": \"ec2:TerminateInstances\", \"Resource\": \"*\"}]}" }
  }
  override_data {
    target = data.aws_ec2_managed_prefix_list.clients
    values = { name = "edh-test1-Clients-IP_V4", max_entries = 16, entries = [{ cidr = "198.51.100.0/24", description = "office" }] }
  }
}

variables {
  aws_region         = "us-east-1"
  edh_cluster_id     = "edh-test1"
  project_name       = "physical-ai"
  bundle_digest      = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
  bundle_revision    = 2
  edh_vpc_id         = "vpc-0e0e001"
  pai_secondary_cidr = "10.30.0.0/16"
  policy_attachments = [
    {
      step_id                = "OP-I1"
      role_name              = "edh-test1-ControllerRole-TEST"
      policy_arn             = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"
      required               = true
      policy_sha256          = "6b8c5ba5c5a7fb8a3eb7d1e4c0e43b0bb4c4b6a8b8a7ccf0a9bbd7c3b7a3c2f1"
      superseded_policy_arns = ["arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000bbbb"]
    },
  ]
  clients_prefix_list = {
    id      = "pl-0b00001"
    entries = [{ cidr = "203.0.113.0/24", description = "Build runners" }]
  }
}

run "applies_the_bundle_steps" {
  command = apply

  variables {
    policy_attachments = [
      {
        step_id                = "OP-I1"
        role_name              = "edh-test1-ControllerRole-TEST"
        policy_arn             = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"
        required               = true
        policy_sha256          = sha256(jsonencode(jsondecode("{\"Version\": \"2012-10-17\", \"Statement\": [{\"Effect\": \"Deny\", \"Action\": \"ec2:TerminateInstances\", \"Resource\": \"*\"}]}")))
        superseded_policy_arns = ["arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000bbbb"]
      },
    ]
  }

  assert {
    condition     = aws_vpc_ipv4_cidr_block_association.pai[0].cidr_block == "10.30.0.0/16" && aws_vpc_ipv4_cidr_block_association.pai[0].vpc_id == "vpc-0e0e001"
    error_message = "OP-N1 associates the secondary CIDR with the EDH VPC."
  }
  assert {
    condition     = length(aws_iam_role_policy_attachment.pai) == 2
    error_message = "Before the swap is finished, the new and the superseded revision are both attached."
  }
  assert {
    condition     = length(aws_ec2_managed_prefix_list_entry.clients) == 1 && aws_ec2_managed_prefix_list_entry.clients["203.0.113.0/24"].prefix_list_id == "pl-0b00001"
    error_message = "OP-N8 adds the client entry."
  }
  assert {
    condition     = output.applied_bundle_digest == var.bundle_digest
    error_message = "The root echoes the digest it applied."
  }
}

run "attaches_one_policy_to_several_roles" {
  # The guardrail goes to EDH's controller role and to its other account-wide roles: one entry per role.
  command = apply

  variables {
    policy_attachments = [
      for role in ["edh-test1-ControllerRole-TEST", "edh-test1-DcvPlacementRole"] : {
        step_id                = "OP-I1"
        role_name              = role
        policy_arn             = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"
        required               = true
        policy_sha256          = sha256(jsonencode(jsondecode("{\"Version\": \"2012-10-17\", \"Statement\": [{\"Effect\": \"Deny\", \"Action\": \"ec2:TerminateInstances\", \"Resource\": \"*\"}]}")))
        superseded_policy_arns = []
      }
    ]
  }

  assert {
    condition     = length(aws_iam_role_policy_attachment.pai) == 2
    error_message = "The same policy is attached to each listed role."
  }
}

run "refuses_one_policy_with_two_hashes" {
  command = plan

  variables {
    policy_attachments = [
      for i, role in ["edh-test1-ControllerRole-TEST", "edh-test1-DcvPlacementRole"] : {
        step_id       = "OP-I1"
        role_name     = role
        policy_arn    = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"
        policy_sha256 = i == 0 ? "1111111111111111111111111111111111111111111111111111111111111111" : "2222222222222222222222222222222222222222222222222222222222222222"
      }
    ]
  }

  expect_failures = [var.policy_attachments]
}

run "finishes_the_revision_swap" {
  command = plan

  variables {
    detach_superseded = true
    policy_attachments = [
      {
        step_id                = "OP-I1"
        role_name              = "edh-test1-ControllerRole-TEST"
        policy_arn             = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"
        policy_sha256          = sha256(jsonencode(jsondecode("{\"Version\": \"2012-10-17\", \"Statement\": [{\"Effect\": \"Deny\", \"Action\": \"ec2:TerminateInstances\", \"Resource\": \"*\"}]}")))
        superseded_policy_arns = ["arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000bbbb"]
      },
    ]
  }

  assert {
    condition     = keys(aws_iam_role_policy_attachment.pai) == ["edh-test1-ControllerRole-TEST|arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0000aaaa"]
    error_message = "With detach_superseded, only the current revision stays attached."
  }
}

run "refuses_a_policy_whose_content_changed" {
  command = plan
  # policy_sha256 from the file-level variables does not match the policy's current document.
  expect_failures = [aws_iam_role_policy_attachment.pai]
}

run "refuses_non_pai_policies" {
  command = plan

  variables {
    policy_attachments = [
      { step_id = "OP-I1", role_name = "edh-test1-ControllerRole-TEST", policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess" },
    ]
  }

  expect_failures = [var.policy_attachments]
}

run "refuses_an_open_client_cidr" {
  command = plan

  variables {
    clients_prefix_list = { id = "pl-0b00001", entries = [{ cidr = "0.0.0.0/0", description = "everyone" }] }
  }

  expect_failures = [var.clients_prefix_list, aws_iam_role_policy_attachment.pai]
}

run "refuses_a_bundle_for_another_vpc" {
  command = plan

  variables {
    edh_vpc_id = "vpc-0f0f009"
  }

  expect_failures = [terraform_data.bundle_matches_cluster]
}

# OP-N8 is idempotent: once this root's entry is in the list, a list at its limit still plans, because the entry is
# not counted twice.
run "a_full_list_that_holds_this_roots_entry_plans_again" {
  command = plan

  override_data {
    target = data.aws_ec2_managed_prefix_list.clients
    values = {
      name        = "edh-test1-Clients-IP_V4"
      max_entries = 2
      entries     = [{ cidr = "198.51.100.0/24", description = "office" }, { cidr = "203.0.113.0/24", description = "Build runners" }]
    }
  }

  variables {
    policy_attachments = []
  }

  assert {
    condition     = length(aws_ec2_managed_prefix_list_entry.clients) == 1
    error_message = "A list that already holds this root's entry and is at its limit still plans."
  }
}

run "refuses_entries_that_do_not_fit" {
  command = plan

  override_data {
    target = data.aws_ec2_managed_prefix_list.clients
    values = { name = "edh-test1-Clients-IP_V4", max_entries = 1, entries = [{ cidr = "198.51.100.0/24", description = "office" }] }
  }

  variables {
    policy_attachments = []
  }

  expect_failures = [aws_ec2_managed_prefix_list_entry.clients]
}
