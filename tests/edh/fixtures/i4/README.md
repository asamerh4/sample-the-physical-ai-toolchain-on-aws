# Fixtures for tests/edh/test_bundle.py

All ids are synthetic: account `111122223333`, EDH cluster `edh-test1`, short made-up resource ids.

- `sample-operator-bundle.json`, `sample-operator-runbook.md`, `sample-operator.tfvars.json`: the one-time setup
  (bundle format `pai-edh-operator-bundle/1`) rendered by `edh-on-aws/infra` itself under `terraform test` with a
  mocked AWS provider: secondary CIDR associated, guardrail not yet attached, one capacity reservation created by
  the root and one listed in `existing_capacity_reservation_ids`, the Batch front door on, one VPC Block Public Access
  exclusion, a candidate image AMI but no promoted one. The tests recompute its digest in Python and compare it with
  Terraform's.
- `portal-cert.pem`: a throw-away self-signed certificate named like EDH's default portal certificate. Only the
  certificate is kept; its private key was discarded when it was generated.

## Regenerate the three sample files

The last run of `edh-on-aws/infra/tests/bundle.tftest.hcl` (`sample_bundle_fixture`) compares what the root renders
with these files byte for byte, so a change of the bundle fails `terraform test` until they are regenerated. That run
prints its outputs even when it fails, so the files come straight from Terraform. From the repository root:

```bash
terraform -chdir=edh-on-aws/infra init -backend=false
terraform -chdir=edh-on-aws/infra test -verbose -json \
  | python3 -c '
import json, sys
names = {"operator_bundle_json": "sample-operator-bundle.json", "operator_bundle_markdown": "sample-operator-runbook.md",
         "operator_tfvars_json": "sample-operator.tfvars.json"}
for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") == "test_state" and event.get("@testrun") == "sample_bundle_fixture":
        for output, name in names.items():
            with open("tests/edh/fixtures/i4/" + name, "w", encoding="utf-8", newline="") as f:
                f.write(event["test_state"]["outputs"][output]["value"])'
terraform -chdir=edh-on-aws/infra test   # now passes
```

Review the diff of the three files before committing them: they are the runbook and the steps an adopter applies.
