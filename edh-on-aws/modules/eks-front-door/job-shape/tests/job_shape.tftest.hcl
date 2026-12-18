# Run with `terraform test` from edh-on-aws/modules/eks-front-door/job-shape. The module is pure (no provider).
#
# The policy tests in tests/edh/test_eks_admission.py evaluate ../fixtures/rendered-policies.json. The first run
# fails when that file no longer matches what this module renders: run ../fixtures/render-golden.sh after every
# change to the policies.

variables {
  namespace            = jsondecode(file("../fixtures/reference-inputs.json")).namespace
  submitter_group      = jsondecode(file("../fixtures/reference-inputs.json")).submitter_group
  service_account_name = jsondecode(file("../fixtures/reference-inputs.json")).service_account_name
  priority_class_name  = jsondecode(file("../fixtures/reference-inputs.json")).priority_class_name
  edh_cluster_ids      = jsondecode(file("../fixtures/reference-inputs.json")).edh_cluster_ids
  region               = jsondecode(file("../fixtures/reference-inputs.json")).region
  pools                = jsondecode(file("../fixtures/reference-inputs.json")).pools
  profiles             = jsondecode(file("../fixtures/reference-inputs.json")).profiles
  limits               = jsondecode(file("../fixtures/reference-inputs.json")).limits
  max_job_seconds      = jsondecode(file("../fixtures/reference-inputs.json")).max_job_seconds
  job_ttl_seconds      = jsondecode(file("../fixtures/reference-inputs.json")).job_ttl_seconds
  outputs              = jsondecode(file("../fixtures/reference-inputs.json")).outputs
}

run "reference_rendering_is_current" {
  command = plan

  assert {
    condition = jsonencode({
      mutating_policy    = output.mutating_policy
      mutating_binding   = output.mutating_binding
      validating_policy  = output.validating_policy
      validating_binding = output.validating_binding
    }) == jsonencode(jsondecode(file("../fixtures/rendered-policies.json")))
    error_message = "fixtures/rendered-policies.json is stale: run edh-on-aws/modules/eks-front-door/fixtures/render-golden.sh and re-run the policy tests (tests/edh/test_eks_admission.py)."
  }
}

run "policies_act_only_on_job_creation_in_the_namespace" {
  command = plan

  assert {
    condition = alltrue([for p in [output.mutating_policy, output.validating_policy] :
      p.spec.matchConstraints.namespaceSelector.matchLabels["kubernetes.io/metadata.name"] == "edh-jobs" &&
      p.spec.matchConstraints.resourceRules == [{ apiGroups = ["batch"], apiVersions = ["v1"], operations = ["CREATE"], resources = ["jobs"] }] &&
      p.spec.failurePolicy == "Fail"
    ])
    error_message = "Both policies match only CREATE of batch/v1 Jobs in the job namespace, and fail closed."
  }
  assert {
    condition     = strcontains(output.mutating_policy.spec.matchConditions[0].expression, "\"pai-edh-submitters\" in request.userInfo.groups")
    error_message = "The mutating policy completes only Jobs that EDH's Kubernetes group creates."
  }
  assert {
    condition     = strcontains(output.validating_policy.spec.validations[0].expression, "\"pai-edh-submitters\" in request.userInfo.groups")
    error_message = "The first check of the guard refuses every creator outside EDH's group."
  }
  assert {
    condition     = output.mutating_policy.spec.reinvocationPolicy == "Never"
    error_message = "The mutating policy runs once (a second run would add the environment twice)."
  }
  assert {
    condition     = output.validating_binding.spec.validationActions == ["Deny"]
    error_message = "The guard denies; it never only warns or audits."
  }
  assert {
    condition     = alltrue([for v in output.validating_policy.spec.validations : !contains(keys(v), "reason")])
    error_message = "The guard keeps the default reason Invalid (HTTP 422); Forbidden would make EDH retry each refusal."
  }
}

run "profiles_are_rendered_with_canonical_quantities_and_output_parts" {
  command = plan

  assert {
    condition = (
      output.profiles["isaac-lab-ppo"].memory == "60Gi" && output.profiles["isaac-lab-ppo"].shm == "8Gi" &&
      output.profiles["isaac-lab-ppo"].scratch == "100Gi" && output.profiles["gpu-check"].scratch == "" &&
      output.profiles["gpu-check"].default_runtime_s == 900 && output.profiles["gr00t-4gpu"].default_runtime_s == 43200
    )
    error_message = "Profile quantities are rendered in canonical form; the default runtime falls back to the cap."
  }
  assert {
    condition = output.profiles["isaac-lab-ppo"].outputs == [
      { name = "CHECKPOINT_BUCKET", parts = ["physical-ai-dev-checkpoints-111122223333"] },
      { name = "CHECKPOINT_PREFIX", parts = ["edh-runs/isaac-lab-ppo/", "{job.name}"] },
      { name = "OUTPUT_S3_URI", parts = ["s3://physical-ai-dev-checkpoints-111122223333/edh-runs/isaac-lab-ppo/", "{job.name}", "/"] },
    ]
    error_message = "Output templates resolve the deploy-time placeholders and keep the job name as a part."
  }
  assert {
    condition     = output.write_prefixes == { "cosmos-8gpu" = "edh-runs/cosmos-8gpu/", "gpu-check" = "edh-runs/gpu-check/", "gr00t-4gpu" = "edh-runs/gr00t-4gpu/", "isaac-lab-ppo" = "edh-runs/isaac-lab-ppo/" }
    error_message = "Each profile writes under <outputs prefix><profile>/."
  }
}

run "default_outputs_when_a_profile_declares_none" {
  command = plan

  variables {
    profiles = {
      only = {
        image         = "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/x@sha256:4444444444444444444444444444444444444444444444444444444444444444"
        gpus          = 1
        cpu           = 2
        memory_gib    = 8
        shm_mib       = 1536
        max_runtime_s = 600
      }
    }
  }

  assert {
    condition = (
      output.profiles.only.outputs == [
        { name = "CHECKPOINT_BUCKET", parts = ["physical-ai-dev-checkpoints-111122223333"] },
        { name = "CHECKPOINT_PREFIX", parts = ["edh-runs/only/", "{job.name}"] },
      ] && output.profiles.only.shm == "1536Mi" && output.profiles.only.tag_uri == "" &&
      output.profiles.only.pool == "gpu" && output.profiles.only.startup_s == 600
    )
    error_message = "A profile without outputs_env gets CHECKPOINT_BUCKET and CHECKPOINT_PREFIX; defaults apply."
  }
}
