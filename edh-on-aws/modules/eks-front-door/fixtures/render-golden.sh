#!/usr/bin/env bash
# Render the admission policies of the job-shape module from fixtures/reference-inputs.json into
# fixtures/rendered-policies.json. The policy tests (tests/edh/test_eks_admission.py) evaluate that file, and the
# module's own test (job-shape/tests/job_shape.tftest.hcl) fails when it is stale, so run this after every change
# to job-shape/*.tf:
#
#   edh-on-aws/modules/eks-front-door/fixtures/render-golden.sh
#
# The job-shape module has no provider: this needs Terraform, no cloud credentials, and writes nothing but the
# golden file (the working directory is a temporary directory that is removed on exit).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
module="$(cd "$here/../job-shape" && pwd)"
work="$(mktemp -d "${TMPDIR:-/tmp}/pai-edh-job-shape.XXXXXX")"
trap 'rm -rf "$work"' EXIT

cat > "$work/main.tf" <<EOF
locals {
  inputs = jsondecode(file("$here/reference-inputs.json"))
}

module "job_shape" {
  source               = "$module"
  namespace            = local.inputs.namespace
  submitter_group      = local.inputs.submitter_group
  service_account_name = local.inputs.service_account_name
  priority_class_name  = local.inputs.priority_class_name
  edh_cluster_ids      = local.inputs.edh_cluster_ids
  region               = local.inputs.region
  pools                = local.inputs.pools
  profiles             = local.inputs.profiles
  limits               = local.inputs.limits
  max_job_seconds      = local.inputs.max_job_seconds
  job_ttl_seconds      = local.inputs.job_ttl_seconds
  outputs              = local.inputs.outputs
}

output "rendered" {
  value = {
    mutating_policy    = module.job_shape.mutating_policy
    mutating_binding   = module.job_shape.mutating_binding
    validating_policy  = module.job_shape.validating_policy
    validating_binding = module.job_shape.validating_binding
  }
}
EOF

(
  cd "$work"
  terraform init -backend=false -input=false >/dev/null
  terraform apply -auto-approve -input=false -lock=false >/dev/null
  terraform output -json rendered
) | python3 -I -c 'import json, sys; print(json.dumps(json.load(sys.stdin), indent=2, sort_keys=True))' \
  > "$here/rendered-policies.json"

echo "wrote $here/rendered-policies.json"
