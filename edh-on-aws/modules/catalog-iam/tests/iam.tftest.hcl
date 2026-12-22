# Offline tests of the catalog-iam module (no providers, no AWS calls):
#   terraform -chdir=edh-on-aws/modules/catalog-iam init -backend=false && terraform -chdir=edh-on-aws/modules/catalog-iam test
# The lock is a small synthetic one: a trainer that produces rl-checkpoint, a producer that only an overlay adds, an
# evaluator that must read from the bucket it writes, a consumer that may also read kept copies, and an entry that
# reads a staged archive.

variables {
  lock = {
    entries = {
      trainer = { compiled = {
        produces = [{ kind = "rl-checkpoint" }]
        inputs   = { dataset = { kinds = ["lerobot-dataset"], format = "s3-prefix", env = "DATASET_S3_URI", scopes = ["datasets"] } }
      } }
      overlay-trainer = { compiled = { produces = [{ kind = "rl-checkpoint" }] } }
      evaluator = { compiled = {
        inputs = { checkpoint = { kinds = ["rl-checkpoint"], format = "bucket-prefix", env_bucket = "DATA_BUCKET", env_prefix = "CHECKPOINT_PREFIX" } }
        rules  = [{ rule = "divisible", setting = "num_envs", by = "gpus" }, { rule = "same-bucket", input = "checkpoint" }]
      } }
      consumer = { compiled = {
        inputs = { checkpoint = { kinds = ["rl-checkpoint"], format = "s3-prefix", env = "CHECKPOINT_S3_URI" } }
      } }
      archived = { compiled = { reads_constants = ["ARCHIVE_S3_URI"] } }
    }
  }
  entry_ids     = ["archived", "consumer", "evaluator", "trainer"]
  partition     = "aws"
  region        = "us-east-1"
  account_id    = "111122223333"
  buckets       = { outputs = "pai-outputs", models = "pai-models", records = "pai-records" }
  scopes        = { datasets = { bucket = "pai-datasets", prefix = "groot-data/" } }
  reads_objects = { archived = ["s3://pai-models/archives/base-model.tar"] }
  secret_arns   = { trainer = ["arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf"] }
}

run "entry_roles" {
  command = plan

  assert {
    condition = (
      one([for s in output.statements["trainer"] : s if s.Sid == "WriteOwnOutputs"]).Resource == ["arn:aws:s3:::pai-outputs/edh-runs/trainer/*"] &&
      one([for s in output.statements["trainer"] : s if s.Sid == "WriteOwnOutputs"]).Action == ["s3:PutObject", "s3:AbortMultipartUpload"]
    )
    error_message = "An entry writes only its own outputs."
  }
  assert {
    condition = (
      jsonencode(one([for s in output.statements["trainer"] : s if s.Sid == "ReadInputs"]).Resource) == jsonencode(["arn:aws:s3:::pai-datasets/groot-data/*"]) &&
      toset([for s in output.statements["trainer"] : "${s.Resource}=${join(",", s.Condition.StringLike["s3:prefix"])}" if startswith(s.Sid, "ListBucket")]) == toset([
        "arn:aws:s3:::pai-datasets=groot-data/*",
        "arn:aws:s3:::pai-outputs=edh-runs/trainer/*",
      ])
    )
    error_message = "An input with a scope reads and lists exactly that scope; listing is limited by s3:prefix."
  }
  assert {
    condition = (
      one([for s in output.statements["trainer"] : s if s.Sid == "WriteOwnRunRecords"]).Resource == [
        "arn:aws:s3:::pai-records/v1/runs/trainer/*",
        "arn:aws:s3:::pai-records/v1/logs/trainer/*",
        "arn:aws:s3:::pai-records/v1/index/*/trainer/*",
      ] &&
      one([for s in output.statements["trainer"] : s if s.Sid == "ReadOwnRunRecords"]).Resource == ["arn:aws:s3:::pai-records/v1/runs/trainer/*"]
    )
    error_message = "An entry writes its own run records and reads its own run records only."
  }
  assert {
    condition = (
      jsonencode(one([for s in output.statements["evaluator"] : s if s.Sid == "ReadInputs"]).Resource) == jsonencode([
        "arn:aws:s3:::pai-outputs/edh-runs/overlay-trainer/*",
        "arn:aws:s3:::pai-outputs/edh-runs/trainer/*",
      ]) && !strcontains(output.policies["evaluator"], "pai-models")
    )
    error_message = "A consumer reads the outputs of every producer of its kind in the lock (overlay producers included), and an input that must use the run's own bucket reads no kept copies."
  }
  assert {
    condition     = contains(one([for s in output.statements["consumer"] : s if s.Sid == "ReadInputs"]).Resource, "arn:aws:s3:::pai-models/edh-runs/trainer/*")
    error_message = "Other consumers may also read kept copies in the models bucket."
  }
  assert {
    condition     = jsonencode(one([for s in output.statements["archived"] : s if s.Sid == "ReadInputs"]).Resource) == jsonencode(["arn:aws:s3:::pai-models/archives/base-model.tar"])
    error_message = "A staged archive is readable as exactly that object."
  }
  assert {
    condition = (
      jsonencode(one([for s in output.statements["trainer"] : s if s.Sid == "ReadConfiguredSecrets"]).Resource) == jsonencode(["arn:aws:secretsmanager:us-east-1:111122223333:secret:physical-ai/hf-token-AbCdEf"]) &&
      length([for s in output.statements["consumer"] : s if s.Sid == "ReadConfiguredSecrets"]) == 0
    )
    error_message = "Only an entry with a configured secret may read it, and only that secret."
  }
  assert {
    condition = alltrue(flatten([
      for id, statements in output.statements : [
        for s in statements :
        !contains(flatten([s.Action]), "*") && !anytrue([for a in flatten([s.Action]) : endswith(a, ":*")]) &&
        (s.Action == "batch:DescribeJobs" || !contains(flatten([s.Resource]), "*")) &&
        !contains(flatten([s.Action]), "iam:PassRole") && !contains(flatten([s.Action]), "s3:DeleteObject") &&
        !anytrue([for a in flatten([s.Action]) : startswith(a, "ecr:")])
      ]
    ]))
    error_message = "No wildcard action, no * resource except batch:DescribeJobs, no role passing, no deletion, no ECR."
  }
  assert {
    condition     = alltrue([for id, statements in output.statements : length([for s in statements : s if s.Sid == "ReadOwnJobTags" && s.Resource == "*"]) == 1])
    error_message = "With verify_owner (default), each role may describe its own job for the owner tag."
  }
  assert {
    condition     = jsonencode(output.producers["evaluator"]) == jsonencode(["overlay-trainer", "trainer"])
    error_message = "Producers are derived from the kinds in the lock."
  }
}

run "eks_union" {
  command = plan

  variables {
    mode      = "eks"
    entry_ids = ["consumer", "trainer"]
  }

  assert {
    condition = (
      !strcontains(output.union_policy, "secretsmanager") && !strcontains(output.union_policy, "batch:DescribeJobs") &&
      jsonencode(one([for s in jsondecode(output.union_policy).Statement : s if s.Sid == "WriteOwnOutputs"]).Resource) == jsonencode([
        "arn:aws:s3:::pai-outputs/edh-runs/consumer/*",
        "arn:aws:s3:::pai-outputs/edh-runs/trainer/*",
      ])
    )
    error_message = "The EKS union never reads secrets or describes Batch jobs, and writes the outputs of the entries it serves."
  }
}

run "without_owner_verification" {
  command = plan

  variables {
    verify_owner = false
  }

  assert {
    condition     = !anytrue([for id, p in output.policies : strcontains(p, "batch:DescribeJobs")])
    error_message = "Without owner verification no role may describe Batch jobs."
  }
}

run "customer_managed_keys" {
  command = plan

  variables {
    kms_key_arns = ["arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000"]
  }

  assert {
    condition = (
      one([for s in output.statements["consumer"] : s if s.Sid == "UseBucketKeysThroughS3"]).Condition.StringEquals["kms:ViaService"] == "s3.us-east-1.amazonaws.com" &&
      one([for s in output.statements["trainer"] : s if s.Sid == "DecryptSecretsThroughSecretsManager"]).Condition.StringEquals["kms:ViaService"] == "secretsmanager.us-east-1.amazonaws.com" &&
      length([for s in output.statements["consumer"] : s if s.Sid == "DecryptSecretsThroughSecretsManager"]) == 0
    )
    error_message = "Customer-managed keys are usable only through S3, and through Secrets Manager only by an entry that reads a secret."
  }
}

run "refuses_an_unknown_entry" {
  command = plan

  variables {
    entry_ids = ["nope"]
  }

  expect_failures = [var.entry_ids]
}
