"""Tests of `pai edh admin bundle render|verify` and `pai edh admin tls-pin` (pai/edh/cmd_bundle.py).

The bundle is the one-time setup: the steps on the EDH side that whoever installs EDH and PAI applies once, with
admin rights. Fixtures in tests/edh/fixtures/i4/ (synthetic ids only, account 111122223333, cluster edh-test1):
- sample-operator-bundle.json, sample-operator-runbook.md, sample-operator.tfvars.json: rendered by
  edh-on-aws/infra itself under `terraform test` with a mocked AWS provider, so the digest checks below compare
  Python against Terraform's own jsonencode output (README.md there shows how to regenerate them).
- portal-cert.pem: a throw-away self-signed certificate (no private key) named like EDH's default certificate.

AWS is never called: `--aws` runs against an in-memory stand-in for boto3. Its IAM policy simulation evaluates the
guardrail document of the bundle with a small model of IAM's rules for the condition operators the guardrail uses
(a missing tag key never equals, so StringNotEquals holds for it). The decisions the model gives for the
reservation rules are the ones IAM's own policy simulator gives for the guardrail next to EDH's controller policy.
Both directions are covered: a complete setup passes, and every missing or wrong step fails with its step id.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_bundle

FIXTURES = Path(__file__).parent / "fixtures" / "i4"
REPO = Path(__file__).resolve().parents[2]
BUNDLE = FIXTURES / "sample-operator-bundle.json"
RUNBOOK = FIXTURES / "sample-operator-runbook.md"
CONTROLLER = "edh-test1-ControllerRole-TEST"
DESKTOP_TAGS = {"pai:protected": "true", "pai:capacity-use": "edh-desktops"}
OPTIONAL_IMAGE_STEPS = ("OP-C7", "OP-C2", "OP-C3.2", "OP-C4.2", "OP-C3.3", "OP-C3.4", "OP-C4.3")
OWNERS = {"EDH administrator", "PAI administrator", "PAI maintainers", "Account administrator",
          "Account administrator (payer account)"}


@pytest.fixture
def doc():
    return json.loads(BUNDLE.read_text(encoding="utf-8"))


@pytest.fixture
def cli():
    group = click.Group(name="edh")
    cmd_bundle.register(group)
    return group


def invoke(cli, args, obj=None):
    return CliRunner().invoke(cli, args, obj=obj if obj is not None else {}, catch_exceptions=False)


def write_bundle(tmp_path, doc, name="physical-ai-dev-edh-test1.bundle.json", fix_digest=True):
    if fix_digest:
        doc["digest"] = cmd_bundle.bundle_digest(doc)
    path = tmp_path / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def step(doc, sid):
    return next(s for s in doc["steps"] if s["id"] == sid)


def all_steps(doc):
    return doc["steps"] + doc["teardown"] + doc["upgrade"]


# ------------------------------------------------------------------------------- a small model of IAM

def _listed(value):
    return [value] if isinstance(value, str) else list(value)


def _condition_holds(condition, context):
    """Every operator block and every key in it must hold. A key missing from the context never equals."""
    for operator, block in (condition or {}).items():
        for key, wanted in block.items():
            wanted, present = _listed(wanted), context.get(key)
            if operator in ("StringEquals", "ForAnyValue:StringEquals"):
                holds = present is not None and any(v in wanted for v in present)
            elif operator == "StringNotEquals":
                holds = present is None or not any(v in wanted for v in present)
            elif operator == "StringLike":
                holds = present is not None and any(fnmatch.fnmatchcase(v, w) for v in present for w in wanted)
            else:
                raise AssertionError(f"the IAM model does not know the condition operator {operator}")
            if not holds:
                return False
    return True


def iam_decisions(documents, actions, resource, context, allowed=lambda action: True):
    """action -> explicitDeny | allowed | implicitDeny, for one resource. ``allowed`` stands for EDH's own policy."""
    decisions = {}
    for action in actions:
        denied = False
        for document in documents:
            for s in document["Statement"]:
                assert not {"NotAction", "NotResource", "NotPrincipal"} & set(s), "the IAM model does not know Not*"
                if s["Effect"] != "Deny":
                    continue
                if (any(fnmatch.fnmatchcase(action.lower(), a.lower()) for a in _listed(s["Action"]))
                        and any(fnmatch.fnmatchcase(resource, r) for r in _listed(s.get("Resource", "*")))
                        and _condition_holds(s.get("Condition"), context)):
                    denied = True
        decisions[action] = "explicitDeny" if denied else ("allowed" if allowed(action) else "implicitDeny")
    return decisions


def guardrail_of(doc):
    return json.loads(doc["inputs"]["policy_documents"]["guardrail"])


RESERVATION = "arn:aws:ec2:us-east-1:111122223333:capacity-reservation/cr-0aaa001"
PROTECTED = {"aws:ResourceTag/pai:protected": ["true"]}
FOR_DESKTOPS = {**PROTECTED, "aws:ResourceTag/pai:capacity-use": ["edh-desktops"]}
FOR_TRAINING = {**PROTECTED, "aws:ResourceTag/pai:capacity-use": ["training"]}


# ------------------------------------------------------------------------------------------- digest

def test_digest_matches_the_one_terraform_rendered(doc):
    assert cmd_bundle.bundle_digest(doc) == doc["digest"]


def test_digest_covers_everything_but_the_header(doc):
    body = {k: v for k, v in doc.items() if k not in ("schema", "revision", "digest")}
    assert set(body) == set(cmd_bundle.BODY_KEYS)
    doc["revision"] = 99  # the revision is not part of the digest
    assert cmd_bundle.bundle_digest(doc) == json.loads(BUNDLE.read_text())["digest"]


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform is not installed")
def test_canonical_json_is_byte_identical_to_terraform_jsonencode(tmp_path):
    value = {"b": "<a&b> \u2028 x\u2029y", "a": [1, 0, 1000, True, False, None, [], {}],
             "é": "ü\u0001\t\n\"\\", "c": {"z": "OP-N1", "y": "pai:protected"}}
    expr = ('jsonencode({ b = "<a&b> \\u2028 x\\u2029y", a = [1, 0, 1000, true, false, null, [], {}], '
            '"é" = "ü\\u0001\\t\\n\\"\\\\", c = { z = "OP-N1", y = "pai:protected" } })')
    proc = subprocess.run(["terraform", "console"], input=expr + "\n", capture_output=True, text=True,
                          cwd=tmp_path, timeout=120, check=True)
    terraform_output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert cmd_bundle.canonical_json(value) == terraform_output


def test_policy_digest_accepts_documents_as_iam_returns_them():
    document = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "ec2:StopInstances",
                                                        "Resource": "*"}]}
    expected = hashlib.sha256(cmd_bundle.canonical_json(document).encode()).hexdigest()
    assert cmd_bundle.policy_digest(document) == expected
    assert cmd_bundle.policy_digest(json.dumps(document, indent=2)) == expected
    assert cmd_bundle.policy_digest("%7B%22Version%22%3A%222012-10-17%22%2C%22Statement%22%3A%5B%7B%22Effect%22"
                                    "%3A%22Deny%22%2C%22Action%22%3A%22ec2%3AStopInstances%22%2C%22Resource%22%3A"
                                    "%22%2A%22%7D%5D%7D") == expected


def test_guardrail_digest_in_the_bundle_matches_its_document(doc):
    guardrail = guardrail_of(doc)
    attachment = doc["inputs"]["policy_attachments"][0]
    assert cmd_bundle.policy_digest(guardrail) == attachment["policy_sha256"]
    assert attachment["policy_arn"].endswith("-" + attachment["policy_sha256"][:8])
    assert all(s["Effect"] == "Deny" for s in guardrail["Statement"])


# ------------------------------------------------------------------------- the guardrail's reservation rules

def test_the_guardrail_lets_edh_launch_only_into_reservations_for_desktops(doc):
    def launch(context):
        return iam_decisions([guardrail_of(doc)], ["ec2:RunInstances"], RESERVATION, context)["ec2:RunInstances"]

    assert launch(PROTECTED) == "explicitDeny", "a pai:protected reservation without the desktop tag stays closed"
    assert launch(FOR_DESKTOPS) == "allowed", "a reservation for desktops is open to EDH's launches"
    assert launch(FOR_TRAINING) == "explicitDeny", "another use is no exemption"
    assert launch({}) == "allowed", "reservations that PAI does not protect are not PAI's business"


def test_the_guardrail_never_lets_edh_change_a_reservation_for_desktops(doc):
    changes = ["ec2:CancelCapacityReservation", "ec2:ModifyCapacityReservation", "ec2:CreateTags", "ec2:DeleteTags"]
    assert list(cmd_bundle.RESERVATION_CHANGE_ACTIONS) == changes
    decisions = iam_decisions([guardrail_of(doc)], changes, RESERVATION, FOR_DESKTOPS)
    assert set(decisions.values()) == {"explicitDeny"}, decisions


def test_the_guardrail_still_closes_protected_subnets_and_the_protected_tag_key(doc):
    guardrail = [guardrail_of(doc)]
    subnet = "arn:aws:ec2:us-east-1:111122223333:subnet/subnet-0f10001"
    assert iam_decisions(guardrail, ["ec2:RunInstances"], subnet, PROTECTED) == {"ec2:RunInstances": "explicitDeny"}
    any_resource = "arn:aws:ec2:us-east-1:111122223333:instance/i-0123456789abcdef0"
    assert iam_decisions(guardrail, ["ec2:CreateTags"], any_resource, {"aws:TagKeys": ["pai:protected"]}) == {
        "ec2:CreateTags": "explicitDeny"}


# -------------------------------------------------------------------------------------- structure

def test_the_rendered_bundle_passes_every_structural_check(doc):
    checks = cmd_bundle.validate_bundle(doc, BUNDLE.read_text())
    assert [c["status"] for c in checks] == ["pass", "pass", "pass"], checks


def test_the_bundle_has_every_step_family(doc):
    ids = [s["id"] for _section, s in cmd_bundle.iter_steps(doc)]
    for family in ("OP-N", "OP-I", "OP-C", "OP-A", "OP-T", "OP-U"):
        assert any(i.startswith(family) for i in ids), family
    assert "OP-N10" in ids, "the VPC Block Public Access exclusion step is part of the bundle"
    n10 = step(doc, "OP-N10")
    assert n10["required"] and n10["owner"] == "EDH administrator"
    assert [c for c in n10["cli"] if "create-vpc-block-public-access-exclusion" in c] == [
        "aws ec2 create-vpc-block-public-access-exclusion --region us-east-1 --subnet-id subnet-0d00001 "
        "--internet-gateway-exclusion-mode allow-bidirectional --tag-specifications "
        "'ResourceType=vpc-block-public-access-exclusion,Tags=[{Key=Project,Value=physical-ai},{Key=Purpose,Value=EDH-endpoints}]'"]


def test_the_bundle_is_the_one_time_setup_without_an_operator_role(doc):
    runbook = RUNBOOK.read_text(encoding="utf-8")
    assert runbook.startswith("# One-time setup of EDH cluster edh-test1 for PAI physical-ai-dev\n")
    assert "There is no ongoing operator" in runbook
    assert {s["owner"] for s in all_steps(doc)} <= OWNERS
    for text in (runbook, BUNDLE.read_text(encoding="utf-8")):
        assert not re.search(r"(?i)EDH operator|handoff|operator token|operator root|operator's", text)


def test_users_self_serve_on_edhs_default_ubuntu_stack(doc):
    ids = [s["id"] for s in doc["steps"]]
    assert "OP-C10" not in ids, "nothing restricts EDH's default VDI profile, which already offers g6e and g7"
    assert "CPU-only" not in BUNDLE.read_text(encoding="utf-8")
    project = step(doc, "OP-C4.1")
    assert project["required"] and project["requires"] == ["OP-C6"]
    assert ("Admin > Projects > pai: add EDH's default Ubuntu 24.04 (x86_64) software stack (base OS ubuntu2404)."
            in project["ui"])
    for sid in OPTIONAL_IMAGE_STEPS:
        assert step(doc, sid)["optional"] and not step(doc, sid)["required"], sid
    assert sum(1 for s in doc["steps"] if s["required"] and s["phase"] == "edh_config") == 3  # OP-C6, OP-C4.1, OP-C5
    assert any(c.startswith("pai edh admin stack create --from-image latest --dry-run")
               for c in step(doc, "OP-C2")["cli"])


def test_no_hpc_workflow_or_apptainer_step(doc):
    for text in (BUNDLE.read_text(encoding="utf-8"), RUNBOOK.read_text(encoding="utf-8")):
        assert not re.search(r"(?i)openpbs|slurm|apptainer|singularity|workflow|application import|/apps/pai", text)
    hpc = [s["id"] for s in all_steps(doc) if "HPC" in json.dumps(s)]
    assert hpc == ["OP-C8"], "HPC appears only in the optional hardening step"
    hardening = step(doc, "OP-C8")
    assert hardening["applicable"] and hardening["optional"] and not hardening["required"]
    assert hardening["ui"] == ["On every HPC queue that other users submit to, add capacity_reservation_id to the "
                               "queue's restricted_parameters (queue_mapping.yml)."]


def test_desktop_reservations_carry_both_tags_and_match_the_exemption(doc):
    reservations = doc["inputs"]["capacity_reservations"]
    assert {r["managed_by"] for r in reservations} == {"edh-on-aws/infra", "existing"}
    assert all(r["tags"] == DESKTOP_TAGS and r["instance_match_criteria"] == "targeted" for r in reservations)
    launch = next(s for s in guardrail_of(doc)["Statement"] if s["Sid"] == "DenyLaunchIntoPaiReservations")
    assert launch["Condition"] == {"StringEquals": {"aws:ResourceTag/pai:protected": "true"},
                                   "StringNotEquals": {"aws:ResourceTag/pai:capacity-use": "edh-desktops"}}
    assert cmd_bundle.DESKTOP_RESERVATION_TAGS == DESKTOP_TAGS


def test_the_reservation_simulation_step_is_rendered_from_the_bundle_values(doc):
    simulation = step(doc, "OP-I1.1")
    assert simulation["required"] and simulation["requires"] == ["OP-I1"] and simulation["cli"] == []
    assert simulation["owner"] == "PAI administrator" and simulation["phase"] == "iam"
    role, region, account = doc["edh"]["controller_role_arn"], doc["pai"]["region"], doc["pai"]["account_id"]
    commands = simulation["verify"]["commands"]
    assert [c.split("  # expect: ")[1] for c in commands] == [
        "explicitDeny (a pai:protected reservation without the desktop tag)", "allowed (a reservation for desktops)",
        "explicitDeny for each"]
    for command in commands:
        assert command.startswith(f"aws iam simulate-principal-policy --policy-source-arn {role} ")
        assert f"--resource-arns 'arn:aws:ec2:{region}:{account}:capacity-reservation/*'" in command
    desktop_tag = "ContextKeyName=aws:ResourceTag/pai:capacity-use,ContextKeyValues=edh-desktops,ContextKeyType=string"
    assert [desktop_tag in c for c in commands] == [False, True, True]


def test_other_formats_are_refused(doc):
    doc["schema"] = "pai-edh-operator-bundle/2"
    with pytest.raises(cmd_bundle.BundleError, match="Unsupported bundle format"):
        cmd_bundle.validate_bundle(doc)


def test_an_edited_bundle_fails_its_digest(doc):
    step(doc, "OP-I1")["cli"][0] = "aws iam attach-role-policy --role-name x --policy-arn arn:aws:iam::aws:policy/AdministratorAccess"
    checks = {c["key"]: c for c in cmd_bundle.validate_bundle(doc)}
    assert checks["bundle.digest"]["status"] == "fail"


@pytest.mark.parametrize("mutate, needle", [
    (lambda d: step(d, "OP-N1").__setitem__("id", "OP-X1"), "invalid step id"),
    (lambda d: step(d, "OP-N2").__setitem__("id", "OP-N1"), "duplicate step id OP-N1"),
    (lambda d: d["teardown"][0].__setitem__("id", "OP-N12"), "does not belong in teardown"),
    (lambda d: step(d, "OP-N2").__setitem__("requires", ["OP-N77"]), "requires unknown step OP-N77"),
    (lambda d: d.__setitem__("steps", [s for s in d["steps"] if not s["id"].startswith("OP-A")]), "OP-A*"),
    (lambda d: step(d, "OP-I1").__setitem__("verify", {}), "a required step needs a verification"),
    (lambda d: step(d, "OP-N1").__setitem__("phase", "anything"), "unknown phase"),
    (lambda d: step(d, "OP-C3.3").__setitem__("required", True), "a step with pending inputs cannot be required"),
])
def test_malformed_steps_fail(doc, mutate, needle):
    mutate(doc)
    doc["digest"] = cmd_bundle.bundle_digest(doc)
    checks = {c["key"]: c for c in cmd_bundle.validate_bundle(doc)}
    assert checks["bundle.digest"]["status"] == "pass"
    assert checks["bundle.steps"]["status"] == "fail" and needle in checks["bundle.steps"]["message"]


@pytest.mark.parametrize("secret", [
    "edh_" + "Q" * 32,
    "AKIA" + "A" * 16,
    "-----BEGIN PRIVATE KEY-----",
])
def test_secret_material_fails_without_being_echoed(doc, secret):
    step(doc, "OP-C6")["notes"].append(f"do not do this: {secret}")
    doc["digest"] = cmd_bundle.bundle_digest(doc)
    raw = json.dumps(doc)
    checks = {c["key"]: c for c in cmd_bundle.validate_bundle(doc, raw)}
    assert checks["bundle.secrets"]["status"] == "fail"
    assert secret not in json.dumps(checks)


def test_the_operator_inputs_match_the_operator_root(doc):
    tfvars = json.loads((FIXTURES / "sample-operator.tfvars.json").read_text())
    declared = set(re.findall(r'^variable "([a-z_]+)"', (REPO / "edh-on-aws/operator/variables.tf").read_text(), re.M))
    assert set(tfvars) <= declared, set(tfvars) - declared
    assert tfvars["bundle_digest"] == doc["digest"]
    for a in tfvars["policy_attachments"]:
        assert re.match(r"^arn:aws:iam::111122223333:policy/physical-ai/pai-", a["policy_arn"])


# ------------------------------------------------------------------------------------ verify (local)

def test_verify_accepts_the_rendered_bundle(cli):
    result = invoke(cli, ["admin", "bundle", "verify", str(BUNDLE), "--json"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.output)
    assert out["schema"] == "pai.edh/v1" and out["ok"] and out["command"] == "admin.bundle.verify"
    assert out["data"]["bundle"]["cluster_id"] == "edh-test1"
    # The promoted AMI is not known yet: the optional stack steps OP-C3.3, OP-C3.4 and OP-C4.3 wait for it.
    pending = [c for c in out["data"]["checks"] if c["status"] == "pending"]
    assert out["data"]["counts"]["pending"] == 3 and all(c["optional"] for c in pending)
    assert all(c["message"].startswith("Optional; waits for stack_ami_ids.promoted") for c in pending)


def test_verify_text_names_the_next_step(cli):
    result = invoke(cli, ["admin", "bundle", "verify", str(BUNDLE)])
    assert result.exit_code == 0
    assert "PENDING" in result.output and "pai edh admin bundle verify --aws" in result.output
    assert "one-time setup" in result.output and "operator" not in result.output


def test_verify_refuses_a_bundle_of_another_cluster(cli):
    result = invoke(cli, ["admin", "bundle", "verify", str(BUNDLE), "--json"], obj={"cluster_id": "edh-other1"})
    assert result.exit_code == 2
    assert "edh-other1" in json.loads(result.output)["error"]["message"]


def test_verify_fails_an_edited_bundle(cli, tmp_path, doc):
    step(doc, "OP-N1")["cli"] = ["aws ec2 associate-vpc-cidr-block --cidr-block 0.0.0.0/0"]
    path = write_bundle(tmp_path, doc, fix_digest=False)
    result = invoke(cli, ["admin", "bundle", "verify", str(path), "--json"])
    assert result.exit_code == 9
    assert any(c["key"] == "bundle.digest" and c["status"] == "fail" for c in json.loads(result.output)["data"]["checks"])


def test_verify_refuses_files_that_are_not_bundles(cli, tmp_path):
    path = tmp_path / "x.bundle.json"
    path.write_text("not json")
    assert invoke(cli, ["admin", "bundle", "verify", str(path)]).exit_code == 2
    path.write_text(json.dumps({"schema": "something-else/1"}))
    assert invoke(cli, ["admin", "bundle", "verify", str(path)]).exit_code == 2


def test_verify_finds_the_newest_bundle_in_build(cli, tmp_path, doc):
    build = tmp_path / "build"
    build.mkdir()
    older = write_bundle(build, copy.deepcopy(doc), name="old.bundle.json")
    os.utime(older, (1, 1))
    write_bundle(build, doc)
    result = invoke(cli, ["admin", "bundle", "verify", "--infra-dir", str(tmp_path), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["data"]["bundle"]["file"].endswith("physical-ai-dev-edh-test1.bundle.json")


def test_verify_without_a_bundle_explains_how_to_get_one(cli, tmp_path):
    result = invoke(cli, ["admin", "bundle", "verify", "--infra-dir", str(tmp_path)])
    assert result.exit_code == 2 and "pai edh admin bundle render" in result.output


# --------------------------------------------------------------------------------- verify --aws

class FakeClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


class NoCredentialsError(Exception):
    pass


READ_ONLY = re.compile(r"^(describe|get|list|simulate)_")


class World:
    """An AWS account in which every AWS step of the sample bundle's one-time setup has been applied."""

    def __init__(self, doc):
        self.doc = doc
        inputs = doc["inputs"]
        self.vpc_cidrs = [("10.20.0.0/16", "associated"), (inputs["pai_secondary_cidr"], "associated")]
        self.subnets = [
            {"SubnetId": s["subnet_id"], "AvailabilityZone": s["az"], "CidrBlock": s["cidr"],
             "MapPublicIpOnLaunch": False,
             "Tags": [{"Key": "pai:protected", "Value": "true"}, {"Key": "pai:network", "Value": "physical-ai-dev"}]}
            for s in inputs["pai_subnets"]]
        self.route_tables = [
            {"RouteTableId": s["route_table_id"], "Associations": [{"SubnetId": s["subnet_id"]}],
             "Routes": [{"DestinationCidrBlock": "10.20.0.0/16", "GatewayId": "local"},
                        {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0f00001"}]}
            for s in inputs["pai_subnets"]]
        self.s3_route_tables = [s["route_table_id"] for s in inputs["pai_subnets"]]
        self.prefix_entries = {"pl-0b00001": ["198.51.100.0/24", "203.0.113.0/24"], "pl-0a00001": ["10.20.0.0/16"]}
        self.attached = {}
        for a in inputs["policy_attachments"]:
            self.attached.setdefault(a["role_name"], set()).add(a["policy_arn"])
        # Each attachment's document is the one with its reviewed digest (OP-I3 can carry two policies).
        by_digest = {hashlib.sha256(text.encode()).hexdigest(): text for text in inputs["policy_documents"].values()}
        self.documents = {a["policy_arn"]: json.loads(by_digest[a["policy_sha256"]])
                          for a in inputs["policy_attachments"]}
        # What EDH's own controller policy allows (it allows launches into reservations of its VPC, and more).
        self.edh_allows = {"ec2:RunInstances", "ec2:CancelCapacityReservation", "ec2:ModifyCapacityReservation",
                           "ec2:CreateTags", "ec2:DeleteTags"}
        self.bpa_mode = "block-ingress"
        self.bpa_exclusions = [{"ExclusionId": "vpcbpa-exclude-0a1", "State": "create-complete",
                                "InternetGatewayExclusionMode": "allow-bidirectional",
                                "ResourceArn": "arn:aws:ec2:us-east-1:111122223333:subnet/subnet-0d00001"}]
        far = datetime(2099, 1, 1, tzinfo=timezone.utc)
        self.reservations = {
            "cr-0aaa001": {"CapacityReservationId": "cr-0aaa001", "InstanceMatchCriteria": "targeted", "State": "active",
                           "InstanceType": "g6e.8xlarge", "AvailabilityZone": "us-east-1a", "EndDate": far,
                           "AvailableInstanceCount": 1, "TotalInstanceCount": 1,
                           "Tags": [{"Key": "pai:protected", "Value": "true"},
                                    {"Key": "pai:capacity-use", "Value": "edh-desktops"}]},
            "cr-0aaa002": {"CapacityReservationId": "cr-0aaa002", "InstanceMatchCriteria": "targeted", "State": "active",
                           "InstanceType": "g6e.4xlarge", "AvailabilityZone": "us-east-1b", "EndDate": far,
                           "AvailableInstanceCount": 1, "TotalInstanceCount": 1,
                           "Tags": [{"Key": "pai:protected", "Value": "true"},
                                    {"Key": "pai:capacity-use", "Value": "edh-desktops"}]},
        }
        self.denied = set()      # "service:operation" that raise AccessDenied
        self.no_credentials = False
        self.calls = []
        self.simulations = []

    # ec2
    def describe_vpcs(self, VpcIds):
        return {"Vpcs": [{"VpcId": VpcIds[0], "CidrBlockAssociationSet": [
            {"CidrBlock": c, "CidrBlockState": {"State": s}} for c, s in self.vpc_cidrs]}]}

    def describe_subnets(self, Filters):
        return {"Subnets": self.subnets}

    def describe_route_tables(self, Filters=None, RouteTableIds=None):
        return {"RouteTables": self.route_tables}

    def describe_vpc_endpoints(self, Filters):
        return {"VpcEndpoints": [{"VpcEndpointId": "vpce-0a1", "RouteTableIds": self.s3_route_tables}]}

    def get_managed_prefix_list_entries(self, PrefixListId):
        return {"Entries": [{"Cidr": c} for c in self.prefix_entries.get(PrefixListId, [])]}

    def describe_managed_prefix_lists(self, Filters):
        return {"PrefixLists": [{"PrefixListId": "pl-0a00001", "PrefixListName": "edh-test1-VPC-IP_V4"}]}

    def describe_vpc_block_public_access_options(self):
        return {"VpcBlockPublicAccessOptions": {"InternetGatewayBlockMode": self.bpa_mode}}

    def describe_vpc_block_public_access_exclusions(self, MaxResults):
        return {"VpcBlockPublicAccessExclusions": self.bpa_exclusions}

    def describe_capacity_reservations(self, CapacityReservationIds):
        return {"CapacityReservations": [self.reservations[i] for i in CapacityReservationIds if i in self.reservations]}

    # iam
    def list_attached_role_policies(self, RoleName, Marker=None):
        arns = sorted(self.attached.get(RoleName, set()))
        if Marker is None and len(arns) > 1:  # exercise IAM-style pagination
            return {"AttachedPolicies": [{"PolicyArn": arns[0]}], "IsTruncated": True, "Marker": "m1"}
        page = arns[1:] if Marker else arns
        return {"AttachedPolicies": [{"PolicyArn": a} for a in page], "IsTruncated": False}

    def get_policy(self, PolicyArn):
        return {"Policy": {"Arn": PolicyArn, "DefaultVersionId": "v1"}}

    def get_policy_version(self, PolicyArn, VersionId):
        return {"PolicyVersion": {"Document": self.documents[PolicyArn], "VersionId": VersionId}}

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns, ContextEntries=()):
        """IAM's policy simulator for a role: the PAI documents attached to it, then EDH's own allows."""
        self.simulations.append({"PolicySourceArn": PolicySourceArn, "ActionNames": list(ActionNames),
                                 "ResourceArns": list(ResourceArns), "ContextEntries": list(ContextEntries)})
        role = PolicySourceArn.rsplit("/", 1)[-1]
        documents = [self.documents[a] for a in sorted(self.attached.get(role, set())) if a in self.documents]
        context = {e["ContextKeyName"]: list(e["ContextKeyValues"]) for e in ContextEntries}
        (resource,) = ResourceArns
        decisions = iam_decisions(documents, ActionNames, resource, context, lambda a: a in self.edh_allows)
        return {"EvaluationResults": [{"EvalActionName": a, "EvalResourceName": resource, "EvalDecision": d}
                                      for a, d in decisions.items()], "IsTruncated": False}


class FakeSession:
    def __init__(self, world):
        self.world = world

    def client(self, name, region_name=None):
        world = self.world

        class Client:
            def __getattr__(self, op):
                def call(**kwargs):
                    world.calls.append((name, op, region_name))
                    if world.no_credentials:
                        raise NoCredentialsError()
                    if f"{name}:{op}" in world.denied:
                        raise FakeClientError("AccessDenied")
                    return getattr(world, op)(**kwargs)
                return call
        return Client()


@pytest.fixture
def world(doc, monkeypatch):
    w = World(doc)
    monkeypatch.setattr(cmd_bundle, "_aws_session", lambda region, profile: FakeSession(w))
    return w


def verify_aws(cli, extra=(), path=BUNDLE):
    result = invoke(cli, ["admin", "bundle", "verify", str(path), "--aws", "--json", *extra])
    return result.exit_code, json.loads(result.output)


def by_step(out):
    return {c["step_id"] or c["key"]: c for c in out["data"]["checks"]}


def test_a_complete_setup_passes(cli, world):
    code, out = verify_aws(cli, ["--allow-pending"])
    assert code == 0, json.dumps(out["data"]["checks"], indent=1)
    checks = by_step(out)
    for sid in ("OP-N1", "OP-N2", "OP-N3", "OP-N4", "OP-N8", "OP-N9", "OP-N10", "OP-I1", "OP-I1.1", "OP-I2", "OP-I3",
                "OP-I4"):
        assert checks[sid]["status"] == "pass", (sid, checks[sid])
    assert checks["OP-C6"]["status"] == "manual"
    assert checks["OP-C7"]["status"] == "manual" and checks["OP-C7"]["optional"]
    assert {c["status"] for k, c in checks.items() if k.startswith("capacity.")} == {"pass"}
    assert all(region == "us-east-1" for _s, _o, region in world.calls), "the bundle's Region is used"
    assert all(READ_ONLY.match(op) for _s, op, _r in world.calls), "verify --aws only reads"


def test_the_reservation_simulation_asks_iam_both_directions(cli, world):
    _code, out = verify_aws(cli, ["--allow-pending"])
    role = world.doc["edh"]["controller_role_arn"]
    resource = "arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*"
    protected = {"ContextKeyName": "aws:ResourceTag/pai:protected", "ContextKeyValues": ["true"],
                 "ContextKeyType": "string"}
    desktops = {"ContextKeyName": "aws:ResourceTag/pai:capacity-use", "ContextKeyValues": ["edh-desktops"],
                "ContextKeyType": "string"}
    assert world.simulations == [
        {"PolicySourceArn": role, "ActionNames": ["ec2:RunInstances"], "ResourceArns": [resource],
         "ContextEntries": [protected]},
        {"PolicySourceArn": role, "ActionNames": ["ec2:RunInstances"], "ResourceArns": [resource],
         "ContextEntries": [protected, desktops]},
        {"PolicySourceArn": role, "ActionNames": list(cmd_bundle.RESERVATION_CHANGE_ACTIONS),
         "ResourceArns": [resource], "ContextEntries": [protected, desktops]},
    ]
    details = by_step(out)["OP-I1.1"]["details"]
    assert details["launch_without_desktop_tag"] == "explicitDeny" and details["launch_with_desktop_tag"] == "allowed"
    assert set(details["changes"].values()) == {"explicitDeny"}


def test_the_reservation_simulation_uses_only_values_of_the_bundle(doc):
    doc["pai"]["region"] = "eu-central-1"
    world = World(doc)
    status, _message, details = cmd_bundle.AwsVerifier(doc, FakeSession(world)).check_op_i1_1(step(doc, "OP-I1.1"))
    assert status == "pass", details
    assert {s["ResourceArns"][0] for s in world.simulations} == {
        "arn:aws:ec2:eu-central-1:111122223333:capacity-reservation/*"}
    assert {s["PolicySourceArn"] for s in world.simulations} == {doc["edh"]["controller_role_arn"]}
    assert {r for _s, _o, r in world.calls} == {"eu-central-1"}
    # The partition comes from the controller role's ARN as well, never from a constant.
    doc["edh"]["controller_role_arn"] = "arn:aws-us-gov:iam::111122223333:role/edh-test1-ControllerRole-TEST"
    world = World(doc)
    cmd_bundle.AwsVerifier(doc, FakeSession(world)).check_op_i1_1(step(doc, "OP-I1.1"))
    assert {s["ResourceArns"][0] for s in world.simulations} == {
        "arn:aws-us-gov:ec2:eu-central-1:111122223333:capacity-reservation/*"}


def test_the_reservation_simulation_needs_the_controller_role(doc):
    doc["edh"]["controller_role_arn"] = None
    verifier = cmd_bundle.AwsVerifier(doc, FakeSession(World(doc)))
    with pytest.raises(cmd_bundle._Skip, match="controller role"):
        verifier.check_op_i1_1(step(doc, "OP-I1.1"))


def test_the_reservation_simulation_fails_while_the_guardrail_is_not_attached(cli, world):
    world.attached[CONTROLLER].discard(world.doc["inputs"]["policy_attachments"][0]["policy_arn"])
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I1.1"]
    assert code == 9 and check["status"] == "fail" and check["required"]
    assert "without pai:capacity-use=edh-desktops is allowed, not explicitDeny" in check["message"]


def test_the_reservation_simulation_catches_an_attached_revision_without_the_exemption(cli, world):
    # A revision from before the exemption is still attached next to the current one. OP-I1 cannot see that
    # (the bundle does not list it), the simulation can.
    old = copy.deepcopy(guardrail_of(world.doc))
    for s in old["Statement"]:
        if s["Sid"] == "DenyLaunchIntoPaiReservations":
            del s["Condition"]["StringNotEquals"]
    old_arn = "arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-0badc0de"
    world.documents[old_arn] = old
    world.attached[CONTROLLER].add(old_arn)
    code, out = verify_aws(cli, ["--allow-pending"])
    checks = by_step(out)
    assert code == 9 and checks["OP-I1"]["status"] == "pass"
    assert checks["OP-I1.1"]["status"] == "fail" and "has no desktop exemption" in checks["OP-I1.1"]["message"]
    assert checks["OP-I1.1"]["details"]["launch_with_desktop_tag"] == "explicitDeny"


def test_the_reservation_simulation_names_a_refusal_outside_pai(cli, world):
    world.edh_allows.discard("ec2:RunInstances")
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I1.1"]
    assert code == 9 and check["status"] == "fail"
    assert "implicitDeny" in check["message"] and "service control policy" in check["message"]


def test_the_reservation_simulation_requires_the_change_denials(cli, world):
    arn = world.doc["inputs"]["policy_attachments"][0]["policy_arn"]
    weakened = copy.deepcopy(world.documents[arn])
    first = next(s for s in weakened["Statement"] if s["Sid"] == "DenyEc2ChangesToPaiProtectedResources")
    first["Action"] = [a for a in first["Action"] if a != "ec2:Cancel*"]
    world.documents[arn] = weakened
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I1.1"]
    assert code == 9 and check["status"] == "fail"
    assert "ec2:CancelCapacityReservation on a desktop reservation is not denied" in check["message"]
    assert by_step(out)["OP-I1"]["status"] == "fail", "the changed content also fails the attachment check"


def test_the_reservation_simulation_needs_its_permission(cli, world):
    world.denied.add("iam:simulate_principal_policy")
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I1.1"]
    assert code == 9 and check["status"] == "skip" and "SimulatePrincipalPolicy" in check["message"]


def test_the_reservation_simulation_only_warns_without_reserved_desktops(cli, world, tmp_path, doc):
    # Without reservations OP-I1.1 is a recommendation: a failed simulation warns.
    step(doc, "OP-I1.1")["required"] = False
    doc["inputs"]["capacity_reservations"] = []
    world.edh_allows.discard("ec2:RunInstances")
    code, out = verify_aws(cli, ["--allow-pending"], path=write_bundle(tmp_path, doc))
    assert code == 0, by_step(out)["OP-I1.1"]
    assert by_step(out)["OP-I1.1"]["status"] == "warn"


def test_optional_pending_steps_never_fail_the_final_verification(cli, world):
    code, out = verify_aws(cli)
    checks = by_step(out)
    assert code == 0, json.dumps(out["data"]["checks"], indent=1)
    assert checks["OP-C3.3"]["status"] == "pending" and checks["OP-C3.3"]["optional"]


def test_required_pending_steps_fail_the_final_verification(cli, world, tmp_path, doc):
    network = step(doc, "OP-N2")
    network["required"], network["pending_inputs"] = False, ["the CIDR association of OP-N1"]
    path = write_bundle(tmp_path, doc)
    code, out = verify_aws(cli, path=path)
    assert code == 9
    assert by_step(out)["OP-N2"]["status"] == "pending" and not by_step(out)["OP-N2"].get("optional")
    assert verify_aws(cli, ["--allow-pending"], path=path)[0] == 0


def test_reserved_settings_come_from_the_reservations(cli, world):
    _code, out = verify_aws(cli, ["--allow-pending"])
    reserved = {r["capacityReservationId"]: r for r in out["data"]["reserved"]}
    assert reserved["cr-0aaa002"] == {"capacityReservationId": "cr-0aaa002", "subnetId": "subnet-0b00001",
                                      "instanceType": "g6e.4xlarge", "endsAt": "2099-01-01T00:00:00Z"}
    assert reserved["cr-0aaa001"]["subnetId"] == "subnet-0a00001"


@pytest.mark.parametrize("breakage, sid, needle", [
    (lambda w: setattr(w, "vpc_cidrs", [("10.20.0.0/16", "associated")]), "OP-N1", "not associated"),
    (lambda w: w.subnets[0].__setitem__("MapPublicIpOnLaunch", True), "OP-N2", "assigns public IP"),
    (lambda w: w.subnets[1].__setitem__("Tags", [{"Key": "edh:ClusterId", "Value": "edh-test1"},
                                                  {"Key": "pai:protected", "Value": "true"}]), "OP-N2", "edh: tag key"),
    (lambda w: w.subnets.pop(), "OP-N2", "no PAI subnet in us-east-1c"),
    (lambda w: w.route_tables[0]["Routes"].append({"DestinationCidrBlock": "203.0.113.0/24", "GatewayId": "igw-0a1"}),
     "OP-N3", "internet gateway"),
    (lambda w: w.route_tables[1]["Routes"].__setitem__(1, {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-0bad001"}),
     "OP-N3", "does not send 0.0.0.0/0"),
    (lambda w: w.prefix_entries.__setitem__("pl-0b00001", ["198.51.100.0/24"]), "OP-N8", "lacks 203.0.113.0/24"),
    (lambda w: w.prefix_entries.__setitem__("pl-0a00001", ["10.20.0.0/16", "10.0.0.0/8"]), "OP-N9", "trusts PAI hosts"),
    (lambda w: w.attached[CONTROLLER].discard(
        w.doc["inputs"]["policy_attachments"][0]["policy_arn"]), "OP-I1", "is not attached"),
    (lambda w: w.documents.__setitem__(next(iter(w.documents)), {"Version": "2012-10-17", "Statement": []}),
     "OP-I1", "no longer has the reviewed content"),
    (lambda w: w.attached[CONTROLLER].discard(
        "arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f"), "OP-I2", "is not attached"),
    (lambda w: setattr(w, "bpa_exclusions", []), "OP-N10", "no exclusion for subnet-0d00001"),
    (lambda w: w.attached["edh-test1-VdiNodeRole-TEST"].clear(), "OP-I3", "is not attached to edh-test1-VdiNodeRole-TEST"),
    (lambda w: w.documents.__setitem__(next(a["policy_arn"] for a in w.doc["inputs"]["policy_attachments"]
                                            if a["step_id"] == "OP-I3"), {"Version": "2012-10-17", "Statement": []}),
     "OP-I3", "no longer has the reviewed content"),
])
def test_a_missing_setup_step_fails_with_its_id(cli, world, breakage, sid, needle):
    breakage(world)
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)[sid]
    assert code == 9, check
    assert check["status"] == "fail" and needle in check["message"], check
    assert check.get("remediation"), "a failed step names its fix"


def test_a_recommended_attachment_only_warns(cli, world):
    world.attached["edh-test1-DcvPlacementRole"].clear()
    code, out = verify_aws(cli, ["--allow-pending"])
    assert code == 0
    assert by_step(out)["OP-I1"]["status"] == "warn"


def test_an_open_or_unprotected_reservation_fails(cli, world):
    world.reservations["cr-0aaa001"]["InstanceMatchCriteria"] = "open"
    world.reservations["cr-0aaa002"]["Tags"] = []
    code, out = verify_aws(cli, ["--allow-pending"])
    checks = by_step(out)
    assert code == 9
    assert "open" in checks["capacity.cr-0aaa001"]["message"]
    assert "not tagged pai:protected" in checks["capacity.cr-0aaa002"]["message"]


def test_a_reservation_without_the_desktop_tag_fails(cli, world):
    # The guardrail denies launches into pai:protected reservations not designated for desktops.
    world.reservations["cr-0aaa002"]["Tags"] = [{"Key": "pai:protected", "Value": "true"}]
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["capacity.cr-0aaa002"]
    assert code == 9
    assert "pai:capacity-use=edh-desktops" in check["message"]
    assert check["remediation"] == ("Apply edh-on-aws/infra again, which restores the tags of the reservations it "
                                    "created.")


def test_a_listed_reservation_without_the_desktop_tag_names_the_fix(cli, world):
    # cr-0aaa001 is listed in existing_capacity_reservation_ids: the next apply of edh-on-aws/infra adds the tags.
    world.reservations["cr-0aaa001"]["Tags"] = [{"Key": "pai:protected", "Value": "true"}]
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["capacity.cr-0aaa001"]
    assert code == 9 and check["remediation"] == "Apply edh-on-aws/infra, which adds both tags."


def test_a_reservation_that_edh_created_is_refused_and_never_offered(cli, world):
    world.reservations["cr-0aaa001"]["Tags"] = [{"Key": "edh:ClusterId", "Value": "edh-test1"},
                                                {"Key": "edh:SessionUuid", "Value": "s-0001"}]
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["capacity.cr-0aaa001"]
    assert code == 9 and "EDH created it (it carries edh:ClusterId, edh:SessionUuid)" in check["message"]
    assert check["remediation"] == "Remove it from existing_capacity_reservation_ids."
    assert [r["capacityReservationId"] for r in out["data"]["reserved"]] == ["cr-0aaa002"]


def test_bpa_candidates_only_warn_when_no_subnet_was_chosen(cli, world, tmp_path, doc):
    doc["inputs"]["vpc_block_public_access"]["subnet_exclusions"] = []
    step(doc, "OP-N10")["required"] = False
    world.bpa_exclusions = []
    code, out = verify_aws(cli, ["--allow-pending"], path=write_bundle(tmp_path, doc))
    assert code == 0
    assert by_step(out)["OP-N10"]["status"] == "warn"


def test_a_reservation_that_ends_soon_warns(cli, world):
    world.reservations["cr-0aaa002"]["EndDate"] = datetime.now(timezone.utc) + timedelta(days=3)
    code, out = verify_aws(cli, ["--allow-pending"])
    assert code == 0
    assert by_step(out)["capacity.cr-0aaa002"]["status"] == "warn"


def test_block_public_access_off_needs_no_exclusion(cli, world):
    world.bpa_mode = "off"
    world.bpa_exclusions = []
    code, out = verify_aws(cli, ["--allow-pending"])
    assert code == 0 and by_step(out)["OP-N10"]["status"] == "pass"


def test_a_check_without_permission_never_passes(cli, world):
    world.denied.add("iam:list_attached_role_policies")
    code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I1"]
    assert code == 9 and check["status"] == "skip" and "ListAttachedRolePolicies" in check["message"]


def test_missing_aws_credentials_exit_with_auth(cli, world):
    world.no_credentials = True
    result = invoke(cli, ["admin", "bundle", "verify", str(BUNDLE), "--aws"])
    assert result.exit_code == 3 and "AWS credentials" in result.output


def test_peering_steps_are_checked_by_effect(doc):
    doc["edh"]["topology"] = "peered"
    doc["inputs"]["peering"] = {"connection_id": "pcx-0a1", "pai_vpc_cidrs": ["10.1.0.0/16"],
                                "edh_route_table_ids": ["rtb-0a00001"]}

    class W:
        def describe_vpc_peering_connections(self, VpcPeeringConnectionIds):
            return {"VpcPeeringConnections": [{"Status": {"Code": "pending-acceptance"}}]}

        def describe_route_tables(self, RouteTableIds):
            return {"RouteTables": [{"RouteTableId": "rtb-0a00001", "Routes": []}]}

    class S:
        def client(self, name, region_name=None):
            return W()

    verifier = cmd_bundle.AwsVerifier(doc, S())
    assert verifier.check_op_p1({})[0] == "fail"
    assert verifier.check_op_p2({})[0] == "fail"


# ------------------------------------------------------------------------------------------- render

def fake_outputs():
    return {
        "operator_bundle_json": {"sensitive": False, "type": "string", "value": BUNDLE.read_text()},
        "operator_bundle_markdown": {"sensitive": False, "type": "string", "value": RUNBOOK.read_text()},
        "operator_tfvars_json": {"sensitive": False, "type": "string",
                                 "value": (FIXTURES / "sample-operator.tfvars.json").read_text()},
        "edh_discovery": {"sensitive": False, "type": "object", "value": {}},
    }


def test_render_writes_the_three_files_byte_for_byte(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_bundle, "terraform_outputs", lambda infra: fake_outputs())
    out_dir = tmp_path / "build"
    result = invoke(cli, ["admin", "bundle", "render", "--infra-dir", str(tmp_path), "--out-dir", str(out_dir), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    files = data["files"]
    assert Path(files["json"]).name == "physical-ai-dev-edh-test1.bundle.json"
    assert Path(files["json"]).read_text() == BUNDLE.read_text()
    assert Path(files["markdown"]).read_text() == RUNBOOK.read_text()
    assert Path(files["tfvars"]).name == "physical-ai-dev-edh-test1.operator.tfvars.json"
    for path in files.values():
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o640
    assert data["steps"]["optional"] == 8 and data["steps"]["pending"] == 0


def test_render_text_names_the_one_time_setup(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_bundle, "terraform_outputs", lambda infra: fake_outputs())
    result = invoke(cli, ["admin", "bundle", "render", "--infra-dir", str(tmp_path), "--out-dir", str(tmp_path / "b")])
    assert result.exit_code == 0
    assert "apply the one-time setup in the runbook, once, with admin rights" in " ".join(result.output.split())
    assert "EDH operator" not in result.output


def test_render_before_apply_explains_what_to_do(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_bundle, "terraform_outputs", lambda infra: {})
    result = invoke(cli, ["admin", "bundle", "render", "--infra-dir", str(tmp_path)])
    assert result.exit_code == 2 and "terraform -chdir=edh-on-aws/infra apply" in result.output


def test_render_refuses_a_bundle_that_fails_its_checks(cli, tmp_path, monkeypatch):
    outputs = fake_outputs()
    damaged = json.loads(outputs["operator_bundle_json"]["value"])
    damaged["steps"][0]["title"] = "changed after rendering"
    outputs["operator_bundle_json"]["value"] = json.dumps(damaged)
    monkeypatch.setattr(cmd_bundle, "terraform_outputs", lambda infra: outputs)
    result = invoke(cli, ["admin", "bundle", "render", "--infra-dir", str(tmp_path), "--out-dir", str(tmp_path / "b")])
    assert result.exit_code == 9
    assert not (tmp_path / "b").exists()


def test_terraform_outputs_runs_terraform_output_json_read_only(tmp_path, monkeypatch):
    seen = {}

    def runner(cmd, **kwargs):
        seen["cmd"] = cmd

        class P:
            returncode = 0
            stdout = json.dumps({"operator_bundle_json": {"value": "{}"}})
            stderr = ""
        return P()

    monkeypatch.setattr(cmd_bundle.shutil, "which", lambda name: "/usr/bin/" + name)
    data = cmd_bundle.terraform_outputs(tmp_path, runner=runner)
    assert seen["cmd"] == ["/usr/bin/terraform", f"-chdir={tmp_path}", "output", "-json"]
    assert data == {"operator_bundle_json": {"value": "{}"}}


# ------------------------------------------------------------------------------------------ tls-pin

def test_tls_pin_from_a_pem_file(cli):
    pem = (FIXTURES / "portal-cert.pem").read_text()
    expected = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    result = invoke(cli, ["admin", "tls-pin", "--from-pem", str(FIXTURES / "portal-cert.pem"), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["tls_pin_sha256"] == expected
    assert data["settings"]["environment"] == "PAI_EDH_TLS_PIN_SHA256"


def test_tls_pin_from_acm_uses_the_shared_tls_module(cli, monkeypatch):
    from pai.edh import tls

    calls = {}

    def fake_pin(arn, region=None, profile=None):
        calls.update(arn=arn, region=region, profile=profile)
        return "ab" * 32

    monkeypatch.setattr(tls, "pin_from_acm", fake_pin)
    arn = "arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000"
    result = invoke(cli, ["admin", "tls-pin", "--from-acm", arn, "--profile", "p1"])
    assert result.exit_code == 0
    assert result.output.splitlines()[0] == "ab" * 32
    assert "export PAI_EDH_TLS_PIN_SHA256=" + "ab" * 32 in result.output
    assert calls == {"arn": arn, "region": None, "profile": "p1"}


def test_tls_pin_maps_errors_to_exit_codes(cli, monkeypatch):
    from pai.edh import tls
    from pai.edh.config import EdhConfigError

    def bad_arn(arn, region=None, profile=None):
        raise EdhConfigError("expected an ACM certificate ARN")

    def denied(arn, region=None, profile=None):
        raise FakeClientError("AccessDeniedException")

    monkeypatch.setattr(tls, "pin_from_acm", bad_arn)
    assert invoke(cli, ["admin", "tls-pin", "--from-acm", "nope"]).exit_code == 2
    monkeypatch.setattr(tls, "pin_from_acm", denied)
    result = invoke(cli, ["admin", "tls-pin", "--from-acm", "arn:aws:acm:us-east-1:111122223333:certificate/x"])
    assert result.exit_code == 3 and "acm:GetCertificate" in result.output


def test_tls_pin_needs_exactly_one_source(cli):
    assert invoke(cli, ["admin", "tls-pin"]).exit_code == 2
    assert invoke(cli, ["admin", "tls-pin", "--from-acm", "a", "--from-pem", str(FIXTURES / "portal-cert.pem")]).exit_code == 2


def test_tls_pin_refuses_a_file_without_a_certificate(cli, tmp_path):
    path = tmp_path / "x.pem"
    path.write_text("nothing here")
    assert invoke(cli, ["admin", "tls-pin", "--from-pem", str(path)]).exit_code == 2


# ------------------------------------------------------------------------------------- registration

def test_register_reuses_an_existing_admin_group():
    group = click.Group(name="edh")
    admin = click.Group(name="admin")
    admin.add_command(click.Command(name="other"))
    group.add_command(admin)
    cmd_bundle.register(group)
    assert group.commands["admin"] is admin
    assert {"other", "bundle", "tls-pin"} <= set(admin.commands)
    assert set(admin.commands["bundle"].commands) == {"render", "verify"}


def test_the_help_describes_the_one_time_setup(cli):
    for args in (["admin", "bundle", "--help"], ["admin", "bundle", "render", "--help"],
                 ["admin", "bundle", "verify", "--help"]):
        result = invoke(cli, args)
        text = " ".join(result.output.split())  # click wraps help text
        assert result.exit_code == 0 and "one-time setup" in text, args
        assert "EDH operator" not in text and "handoff" not in text, args


def test_the_pai_cli_exposes_the_commands():
    from pai.commands import edh

    names = set(edh.edh_group.commands)
    if "admin" not in names:
        edh.register_subcommands(edh.edh_group)
    admin = edh.edh_group.commands["admin"]
    assert {"bundle", "tls-pin"} <= set(admin.commands)


def test_an_optional_run_records_policy_that_is_not_attached_only_warns(cli, world):
    world.attached["edh-test1-VdiNodeRole-TEST"] = {
        arn for arn in world.attached["edh-test1-VdiNodeRole-TEST"] if not arn.endswith("/pai-dev-edh-runs-read")}
    _code, out = verify_aws(cli, ["--allow-pending"])
    check = by_step(out)["OP-I4"]
    assert check["status"] == "warn" and "recommended" in check["message"]

