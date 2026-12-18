"""Tests for `pai edh doctor` (pai/edh/cmd_doctor.py) and the EDH section of `pai doctor`.

Offline: EDH answers come from sanitized fixtures (tests/edh/fixtures/i7), AWS answers from a fake session over
sanitized read-only responses, the network and TLS from fake probes. One end-to-end test runs the real client
and the real certificate pin against the loopback EDH stand-in of conftest.py. Each area is tested in both
directions: a healthy, entitled setup passes; a missing, expired, unentitled or unprotected one fails or warns
with a remediation. The doctor must only read: every EDH call is a GET, every AWS call a read.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import click
import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner

from pai.edh import client as edh_client
from pai.edh import cmd_doctor as doctor_mod
from pai.edh import credentials
from pai.edh.config import EdhConfigError, EdhSettings
from pai.edh.credentials import TokenRecord
from pai.edh.tls import TlsPinError

FIX = Path(__file__).parent / "fixtures" / "i7"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
TOKEN = "edh_TESTTOKEN" + "0" * 39  # 48 characters after edh_, EDH hint edh_TEST...000
PIN = "ab" * 32
SECRET_MARKERS = ("SECRET-", TOKEN)
READ_ONLY_PREFIXES = ("get_", "describe_", "list_", "simulate_")


# --------------------------------------------------------------------------------------------------- helpers

def fx(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def full_scope() -> dict:
    """The CLI's user scope document plus GET /api/ldap/user, which EDH's stack lookup needs."""
    doc = json.loads(doctor_mod.SCOPE_DOCUMENT.read_text())
    doc["allow"]["/api/ldap/user"] = ["GET"]
    return doc


def settings(**overrides) -> EdhSettings:
    values = dict(cluster_id="edh-example", endpoint="https://portal.edh.example.com", user="jdoe",
                  tls_pin_sha256=PIN, region="us-east-2", project="pai", instance_type="g6e.4xlarge",
                  fallback_instance_types=("g6e.8xlarge",))
    values.update(overrides)
    return EdhSettings(**values)


def record(**overrides) -> TokenRecord:
    values = dict(user="jdoe", token=TOKEN, token_id=42, expires_at="2027-01-19T10:00:00Z")
    values.update(overrides)
    return TokenRecord(**values)


class FakeStore:
    def __init__(self, rec=None, source="secretsmanager", error=None, path=None):
        self.rec, self.source, self.error, self.path = rec, source, error, path
        self.warnings = []

    def get(self):
        if self.error is not None:
            raise self.error
        if self.rec is None:
            raise edh_client.EdhNotLoggedIn(None, "not logged in to EDH: run `pai edh login`")
        return self.rec

    def state_path(self):
        return self.path

    def cluster_id(self):
        return getattr(self.rec, "cluster_id", None)


class FakeClient:
    """Replays fixtures by path and refuses anything but a plain GET."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.calls = []

    def request(self, method, path, params=None, json=None, form=None):  # noqa: A002 - client signature
        self.calls.append((method, path, dict(params or {})))
        assert method == "GET", f"the doctor sent {method} {path}"
        assert json is None and form is None, "the doctor sent a request body"
        answer = self.routes.get(path)
        if answer is None:
            raise edh_client.error_from_response(404, "Not Found", is_json=False)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer["response"]["status"], answer["response"]["body"]
        if 200 <= status < 300 and body.get("success"):
            return copy.deepcopy(body["message"])
        raise edh_client.error_from_response(status, body)


class FakeProbes:
    def __init__(self, addresses=("192.0.2.10",), resolve_error=None, connect_error=None, tls_error=None,
                 sha256=PIN, not_after=None):
        self.addresses, self.resolve_error, self.connect_error = list(addresses), resolve_error, connect_error
        self.tls_error, self.sha256, self.not_after = tls_error, sha256, not_after

    def resolve(self, host, port):
        if self.resolve_error:
            raise self.resolve_error
        return self.addresses

    def connect(self, host, port):
        if self.connect_error:
            raise self.connect_error
        return True

    def tls(self, s, host, port):
        if self.tls_error:
            raise self.tls_error
        return {"sha256": self.sha256, "protocol": "TLSv1.3", "not_after": self.not_after}


def tokens_answer(**fields) -> dict:
    data = fx("user_tokens__live_scope.json")
    data["response"]["body"]["message"][0].update(fields)
    return data


def answer(message, status=200) -> dict:
    return {"response": {"status": status, "body": {"success": 200 <= status < 300, "message": message}}}


def healthy_routes(**overrides) -> dict:
    definitions = fx("job_definition__with_pai.json")
    body = definitions["response"]["body"]
    body["message"] = [d for d in body["message"] if d.get("type") != "multinode"]
    routes = {
        "/api/user/tokens": tokens_answer(permissions=full_scope()),
        "/api/user/resources_permissions": fx("resources_permissions__ok.json"),
        "/api/dcv/virtual_desktops/instance_type_specs": fx("instance_type_specs__ok.json"),
        "/api/cost_management/budget": fx("budget__ok.json"),
        "/api/dcv/virtual_desktops/list": fx("list__empty.json"),
        "/api/containers/batch/job_queue": fx("job_queue__with_pai.json"),
        "/api/containers/batch/job_definition": definitions,
    }
    routes.update(overrides)
    return routes


def stack_answer(mutate) -> dict:
    data = fx("resources_permissions__ok.json")
    stack = next(s for s in data["response"]["body"]["message"]["software_stacks"] if s["stack_name"] == "pai-isaacsim6")
    mutate(stack)
    return data


def make_doctor(routes=None, store=None, probes=None, aws=None, **settings_overrides) -> doctor_mod.Doctor:
    return doctor_mod.Doctor(settings(**settings_overrides), client=FakeClient(routes or healthy_routes()),
                             store=store or FakeStore(record()), probes=probes or FakeProbes(), aws_session=aws,
                             now=NOW)


def run(doctor, aws=False) -> dict:
    doctor.run(aws=aws)
    return {c.key: c for c in doctor.checks}


def client_error(code, operation="Operation"):
    return ClientError({"Error": {"Code": code, "Message": f"{code} (test)"}}, operation)


def rendered(doctor) -> str:
    lines = []
    doctor_mod.render_text(doctor, echo=lambda message="", **kwargs: lines.append(str(message)))
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------- AWS fakes

def _ssm_get_parameters(data, Names):
    values = data["ssm_parameters"]
    return {"Parameters": [{"Name": n, "Type": "String", "Value": values[n]} for n in Names if n in values],
            "InvalidParameters": [n for n in Names if n not in values]}


def _simulate(data, PolicySourceArn, ActionNames, ResourceArns, ContextEntries):
    context = {e["ContextKeyName"]: e["ContextKeyValues"][0] for e in ContextEntries}
    protected = context.get("aws:ResourceTag/pai:protected") == "true"
    # The guardrail's exemption: launches into reservations that back reserved desktops (both PAI tags).
    exempt = (context.get("aws:ResourceTag/pai:capacity-use") == "edh-desktops"
              and not data.get("guardrail_without_desktop_exemption"))
    results = []
    for action in ActionNames:
        if protected and not (exempt and action == "ec2:RunInstances"):
            results.append({"EvalActionName": action, "EvalResourceName": ResourceArns[0], "EvalDecision": "explicitDeny",
                            "MatchedStatements": [{"SourcePolicyId": data["guardrail_policy_name"],
                                                   "SourcePolicyType": "IAM Policy"}],
                            "OrganizationsDecisionDetail": {"AllowedByOrganizations": True}})
        else:
            results.append({"EvalActionName": action, "EvalResourceName": ResourceArns[0], "EvalDecision": "allowed",
                            "MatchedStatements": [], "OrganizationsDecisionDetail": {"AllowedByOrganizations": True}})
    return {"EvaluationResults": results, "IsTruncated": False}


def _attached(data, RoleName, Marker=None):
    if RoleName != data["ssm_parameters"]["/edh/edh-example/configuration/ControllerIAMRole"]:
        raise client_error("NoSuchEntity", "ListAttachedRolePolicies")
    names = data["controller_attached_policies"] + [data["guardrail_policy_name"]]
    return {"AttachedPolicies": [{"PolicyName": n, "PolicyArn": f"arn:aws:iam::111122223333:policy/{n}"} for n in names],
            "IsTruncated": False}


def _reservations(data, CapacityReservationIds=None, Filters=None):
    items = data["capacity_reservations"]
    if CapacityReservationIds:
        items = [c for c in items if c["CapacityReservationId"] in CapacityReservationIds]
    return {"CapacityReservations": copy.deepcopy(items)}


def _subnets(data, SubnetIds=None, Filters=None):
    if SubnetIds:
        found = [s for s in data["subnets"] if s["SubnetId"] in SubnetIds]
        if not found:
            raise client_error("InvalidSubnetID.NotFound", "DescribeSubnets")
        return {"Subnets": found}
    return {"Subnets": data.get("pai_subnets", [])}


def _no_function(name):
    raise client_error("ResourceNotFoundException", "GetFunctionConfiguration")


DEFAULTS = {
    ("sts", "get_caller_identity"): lambda data: data["sts_get_caller_identity"],
    ("ssm", "get_parameters"): _ssm_get_parameters,
    ("iam", "simulate_principal_policy"): _simulate,
    ("iam", "list_attached_role_policies"): _attached,
    ("ec2", "describe_capacity_reservations"): _reservations,
    ("ec2", "describe_subnets"): _subnets,
    ("ec2", "describe_vpc_block_public_access_options"):
        lambda data: {"VpcBlockPublicAccessOptions": data["bpa_options"]},
    ("ec2", "describe_vpc_block_public_access_exclusions"):
        lambda data, MaxResults=None, NextToken=None: {"VpcBlockPublicAccessExclusions": data["bpa_exclusions"]},
    ("elbv2", "describe_load_balancers"): lambda data, Marker=None: {"LoadBalancers": data["load_balancers"]},
    ("ec2", "describe_nat_gateways"): lambda data, Filters=None: {"NatGateways": data["nat_gateways"]},
    ("lambda", "get_function_configuration"): lambda data, FunctionName: _no_function(FunctionName),
}


class FakeSession:
    """A boto3-like session over aws_cluster.json. ``overrides[(service, operation)]`` is a value, an exception
    or a callable taking the same keyword arguments."""

    def __init__(self, data=None, overrides=None, region="us-east-2"):
        self.data = data if data is not None else fx("aws_cluster.json")
        self.overrides = overrides or {}
        self.region_name = region
        self.calls = []

    def client(self, service, **kwargs):
        session = self

        class _Client:
            def __getattr__(self, operation):
                def call(**params):
                    session.calls.append((service, operation, params))
                    assert operation.startswith(READ_ONLY_PREFIXES), f"the doctor called {service}.{operation}"
                    override = session.overrides.get((service, operation))
                    if isinstance(override, Exception):
                        raise override
                    if callable(override):
                        return override(**params)
                    if override is not None:
                        return copy.deepcopy(override)
                    return DEFAULTS[(service, operation)](session.data, **params)
                return call

        return _Client()


# --------------------------------------------------------------------------------------------------- healthy path

def test_healthy_setup_passes_and_only_reads():
    doctor = make_doctor(batch={"default_queue": "pai-dev-gpu"})
    checks = run(doctor)
    assert not doctor.failed, [c.as_dict() for c in doctor.checks if c.status == "fail"]
    for key in ("cfg.endpoint", "cfg.cluster", "cfg.user", "cfg.tls", "net.reach", "tls.verify", "token.local",
                "token.server", "token.scope", "token.breadth", "catalog.stack", "catalog.profile",
                "catalog.project", "budget.desktop", "desktops.active", "batch.queues", "batch.definitions",
                "cfg.availability", "edh.version"):
        assert checks[key].status == "pass", (key, checks[key].message)
    assert checks["edh.version"].details == {"release": "26.11.0", "source": "api"}
    assert {method for method, _, _ in doctor.client.calls} == {"GET"}
    assert ("GET", "/api/dcv/virtual_desktops/list", {"is_active": "true"}) in doctor.client.calls
    assert ("GET", "/api/user/resources_permissions",
            {"virtual_desktops": "all", "exclude_columns": "thumbnail"}) in doctor.client.calls


def test_the_doctor_builds_a_client_that_never_renews_the_token(monkeypatch):
    seen = {}

    class Spy:
        def __init__(self, s, store=None, **kwargs):
            seen.update(kwargs, store=store)

    monkeypatch.setattr(edh_client, "EdhClient", Spy)
    store = FakeStore(record())
    doctor_mod.build_doctor(obj={"settings": settings(), "store": store})
    assert seen["auto_renew"] is False
    assert seen["store"] is store


def test_output_never_contains_tokens_or_desktop_credentials():
    doctor = make_doctor(routes=healthy_routes(**{"/api/dcv/virtual_desktops/list": fx("list__four_desktops.json")}))
    doctor.run()
    text = rendered(doctor) + json.dumps(doctor_mod.result_data(doctor), default=str)
    for marker in SECRET_MARKERS:
        assert marker not in text
    rows = next(c for c in doctor.checks if c.key == "desktops.active").details["desktops"]
    assert set(rows[0]) == {"name", "uuid", "state", "instance_type", "os_family", "availability"}


# --------------------------------------------------------------------------------------------------- configuration

def test_settings_that_cannot_load_are_reported():
    doctor = doctor_mod.Doctor(None, settings_error=EdhConfigError("invalid EDH cluster id 'x'"), now=NOW)
    doctor.run()
    assert [(c.key, c.status) for c in doctor.checks] == [("cfg.resolve", "fail")]
    assert "pai edh login" in doctor.checks[0].remediation


@pytest.mark.parametrize("endpoint", ["http://portal.edh.example.com", "https://portal.edh.example.com/portal", None])
def test_only_an_https_origin_is_accepted_and_nothing_is_sent_otherwise(endpoint):
    doctor = make_doctor(endpoint=endpoint)
    checks = run(doctor)
    assert checks["cfg.endpoint"].status == "fail"
    assert checks["net.reach"].status == "skip" and checks["tls.verify"].status == "skip"
    assert checks["token.server"].status == "skip"
    assert doctor.client.calls == []


def test_cluster_id_and_user_name_follow_edh_rules():
    checks = run(make_doctor(cluster_id="edh-waytoolongname", user="bad user"))
    assert checks["cfg.cluster"].status == "fail"
    assert checks["cfg.user"].status == "fail"


def test_endpoint_pin_and_user_come_from_the_stored_token():
    rec = record(endpoint="https://portal.edh.example.com", tls_pin_sha256=PIN, cluster_id="edh-example")
    checks = run(make_doctor(store=FakeStore(rec, source="secretsmanager"), endpoint=None, tls_pin_sha256=None,
                             user=None))
    assert checks["cfg.endpoint"].status == "pass"
    assert checks["cfg.tls"].status == "pass" and "pin" in checks["cfg.tls"].message
    assert checks["cfg.user"].status == "pass"


def test_an_environment_token_does_not_choose_the_endpoint():
    rec = record(endpoint="https://elsewhere.example.net")
    checks = run(make_doctor(store=FakeStore(rec, source="env"), endpoint=None))
    assert checks["cfg.endpoint"].status == "fail"


def test_no_pin_and_no_ca_bundle_warns_with_the_pin_procedure():
    checks = run(make_doctor(tls_pin_sha256=None, probes=FakeProbes(sha256="cd" * 32)))
    assert checks["cfg.tls"].status == "warn"
    assert "tls-pin --from-acm" in checks["cfg.tls"].remediation


@pytest.mark.parametrize("overrides, status, text", [
    ({"workday_window": (1140, 480)}, "fail", "overnight"),
    ({"availability_default": "reserved"}, "fail", "edh.reserved block"),
    ({"availability_default": "always"}, "warn", "around the clock"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
                   "instance_type": "g6e.4xlarge", "ends_at": "2026-12-23T00:00:00Z"}}, "warn", "ends in"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
                   "instance_type": "g6e.4xlarge", "ends_at": "2026-12-01T00:00:00Z"}}, "fail", "ended"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222"}}, "fail", "missing subnet_id"),
])
def test_availability_settings(overrides, status, text):
    check = run(make_doctor(**overrides))["cfg.availability"]
    assert check.status == status and text in check.message, check.message


def test_default_availability_is_workday_hold():
    check = run(make_doctor())["cfg.availability"]
    assert check.status == "pass" and "08:00-19:00 UTC" in check.message


# --------------------------------------------------------------------------------------------------- network and TLS

def test_unreachable_private_endpoint_points_to_the_private_path():
    doctor = make_doctor(probes=FakeProbes(connect_error=TimeoutError("timed out")))
    checks = run(doctor)
    assert checks["net.reach"].status == "fail" and "VPN" in checks["net.reach"].remediation
    assert checks["tls.verify"].status == "skip" and doctor.client.calls == []


def test_unreachable_public_endpoint_points_to_the_allow_list_and_block_public_access(monkeypatch):
    monkeypatch.setattr(doctor_mod, "_is_private", lambda address: False)
    check = run(make_doctor(probes=FakeProbes(connect_error=TimeoutError("timed out"))))["net.reach"]
    assert check.status == "fail"
    assert "allow-list" in check.remediation and "VPC Block Public Access" in check.remediation


def test_unresolvable_endpoint_fails():
    import socket

    check = run(make_doctor(probes=FakeProbes(resolve_error=socket.gaierror("Name or service not known"))))["net.reach"]
    assert check.status == "fail" and "does not resolve" in check.message


def test_pin_mismatch_fails_before_any_request():
    doctor = make_doctor(probes=FakeProbes(tls_error=TlsPinError("the EDH server certificate does not match")))
    checks = run(doctor)
    assert checks["tls.verify"].status == "fail"
    assert "tls-pin --from-acm" in checks["tls.verify"].remediation
    assert checks["token.server"].status == "skip"
    assert doctor.client.calls == []


def test_presented_certificate_is_compared_with_the_pin_again_and_never_shown():
    check = run(make_doctor(probes=FakeProbes(sha256="cd" * 32)))["tls.verify"]
    assert check.status == "fail" and "does not match" in check.message
    # What a man in the middle would present is never reported, so nobody is invited to trust it on first use.
    shown = json.dumps({"message": check.message, "details": check.details, "remediation": check.remediation})
    assert "cd" * 32 not in shown and "presented_sha256" not in shown


@pytest.mark.parametrize("not_after, status", [("Jan  5 12:00:00 2027 GMT", "warn"),
                                               ("Dec  1 12:00:00 2026 GMT", "fail"),
                                               ("Dec  1 12:00:00 2027 GMT", "pass")])
def test_certificate_expiry(not_after, status):
    assert run(make_doctor(probes=FakeProbes(not_after=not_after)))["tls.verify"].status == status


def test_real_client_and_pin_against_the_loopback_edh(edh_server, edh_certs, edh_kit):
    """End to end over TLS: the shared pinned context, the real client and the doctor's probes."""
    edh_server.ok("GET", "/api/user/tokens", [{
        "id": 7, "name": "pai-cli-jdoe", "hint": TokenRecord(user=edh_kit.USER, token=edh_kit.TOKEN).hint, "permissions": full_scope(),
        "expires_at": "2099-01-01T00:00:00Z", "renewable": True, "renewal_count": 0, "max_renewals": 1000}])
    for name in ("resources_permissions__ok.json", "instance_type_specs__ok.json", "budget__ok.json",
                 "list__empty.json", "job_queue__edh_default.json", "job_definition__edh_default.json"):
        fixture = fx(name)
        edh_server.route("GET", fixture["request"]["path"], body=fixture["response"]["body"])
    s = edh_kit.make_settings(edh_server.url, tls_pin_sha256=edh_certs.default_pin, project="pai",
                              instance_type="g6e.4xlarge")
    store = credentials.TokenStore(s, layers=("env",),
                                   environ={"PAI_EDH_TOKEN": edh_kit.TOKEN, "PAI_EDH_USER": edh_kit.USER})
    doctor = doctor_mod.build_doctor(obj={"settings": s, "store": store})
    checks = run(doctor)
    assert checks["tls.verify"].status == "pass" and checks["tls.verify"].details["sha256"] == edh_certs.default_pin
    assert checks["token.server"].status == "pass" and checks["catalog.stack"].status == "pass"
    assert not doctor.failed, [c.as_dict() for c in doctor.checks if c.status == "fail"]
    assert edh_server.requests and {r.method for r in edh_server.requests} == {"GET"}
    assert "/api/user/tokens/7/renew" not in {r.path for r in edh_server.requests}

    wrong = edh_kit.make_settings(edh_server.url, tls_pin_sha256="cd" * 32)
    sent_before = len(edh_server.requests)
    wrong_store = credentials.TokenStore(wrong, layers=("env",),
                                         environ={"PAI_EDH_TOKEN": edh_kit.TOKEN, "PAI_EDH_USER": edh_kit.USER})
    checks = run(doctor_mod.build_doctor(obj={"settings": wrong, "store": wrong_store}))
    assert checks["tls.verify"].status == "fail"
    assert len(edh_server.requests) == sent_before  # nothing was sent to a server with the wrong certificate


# --------------------------------------------------------------------------------------------------- token

def test_not_logged_in_skips_every_api_check():
    doctor = make_doctor(store=FakeStore(None))
    checks = run(doctor)
    assert checks["token.local"].status == "fail" and checks["token.local"].remediation == "Run `pai edh login`."
    assert checks["token.server"].status == "skip" and doctor.client.calls == []


def test_a_token_for_another_cluster_is_refused():
    err = EdhConfigError("the stored token belongs to cluster edh-other, not edh-example")
    check = run(make_doctor(store=FakeStore(error=err)))["token.local"]
    assert check.status == "fail" and "edh-other" in check.message


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_token_file_readable_by_others_fails(tmp_path):
    path = tmp_path / "edh-example.json"
    path.write_text("{}")
    path.chmod(0o644)
    check = run(make_doctor(store=FakeStore(record(), source="file", path=path)))["token.local"]
    assert check.status == "fail" and "chmod 600" in check.remediation


@pytest.mark.parametrize("fields, source, status, text", [
    ({"expires_at": "2026-12-19T00:00:00Z"}, "secretsmanager", "fail", "expired"),
    ({"expires_at": "2026-12-21T12:00:00Z"}, "secretsmanager", "pass", "renews it"),
    ({"expires_at": "2026-12-21T12:00:00Z", "renewable": False}, "secretsmanager", "warn", "cannot be renewed"),
    ({"expires_at": "2026-12-21T12:00:00Z", "renewal_count": 1000}, "file", "warn", "cannot be renewed"),
    ({"expires_at": "2026-12-21T12:00:00Z"}, "env", "warn", "PAI_EDH_TOKEN"),
    ({"expires_at": None}, "secretsmanager", "warn", "never expires"),
    ({}, "keychain", "pass", "renewable"),
])
def test_token_lifetime_on_the_server(fields, source, status, text):
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions=full_scope(), **fields)})
    check = run(make_doctor(routes=routes, store=FakeStore(record(), source=source)))["token.server"]
    assert check.status == status and text in check.message, check.message


def test_a_refused_token_fails_and_stops_the_api_checks():
    routes = healthy_routes(**{"/api/user/tokens": edh_client.error_from_response(
        401, {"success": False, "message": "Not authorized"})})
    doctor = make_doctor(routes=routes)
    checks = run(doctor)
    assert checks["token.server"].status == "fail" and checks["token.server"].details["http_status"] == 401
    assert checks["catalog.stack"].status == "skip"
    assert [path for _, path, _ in doctor.client.calls] == ["/api/user/tokens"]


def test_tokens_turned_off_for_the_user():
    routes = healthy_routes(**{"/api/user/tokens": edh_client.error_from_response(
        400, {"success": False, "message": "Feature not available on this EDH cluster."})})
    check = run(make_doctor(routes=routes))["token.server"]
    assert check.status == "fail" and "turned off" in check.message


def test_a_token_missing_from_the_list_fails():
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(id=99, hint="edh_OTHE...xyz")})
    checks = run(make_doctor(routes=routes))
    assert checks["token.server"].status == "fail"
    assert checks["token.scope"].status == "skip"


def test_a_token_without_an_id_is_found_by_its_hint():
    checks = run(make_doctor(store=FakeStore(record(token_id=None))))
    assert checks["token.server"].status == "pass" and checks["token.server"].details["id"] == 42


# --------------------------------------------------------------------------------------------------- scope

def test_the_recorded_token_scope_misses_the_ldap_lookup_and_the_policy_read():
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(),
                               "/api/user/resources_permissions": fx("resources_permissions__ldap_scope_500.json")})
    checks = run(make_doctor(routes=routes))
    scope = checks["token.scope"]
    assert scope.status == "warn"
    assert "GET /api/ldap/user" in scope.message and "GET /api/user/tokens/policy" in scope.message
    assert "GET /api/user/tokens/policy" in scope.details["missing_from_scope_document"]
    assert checks["catalog.stack"].status == "fail" and "/api/ldap/user" in checks["catalog.stack"].message
    assert checks["catalog.profile"].status == "skip" and checks["budget.desktop"].status == "skip"


def test_a_token_that_cannot_list_desktops_fails():
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions={"allow": {"/api/user/tokens": ["GET"]}})})
    doctor = make_doctor(routes=routes)
    checks = run(doctor)
    assert checks["token.scope"].status == "fail" and "desktop list / show" in checks["token.scope"].message
    assert checks["catalog.stack"].status == "skip" and checks["desktops.active"].status == "skip"
    assert [path for _, path, _ in doctor.client.calls] == ["/api/user/tokens"]


def test_a_broad_token_is_flagged():
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions={"allow": {"/api/*": ["*"]}})})
    check = run(make_doctor(routes=routes))["token.breadth"]
    assert check.status == "warn"
    assert "/api/*" in check.message and "POST /api/user/tokens" in check.message


def test_a_token_older_than_the_scope_document_warns():
    scope = full_scope()
    del scope["allow"]["/api/dcv/session_sharing/users/search"]  # a path that `share grant` reads first
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions=scope)})
    check = run(make_doctor(routes=routes))["token.scope"]
    assert check.status == "warn" and "share grant" in check.message and "users/search" in check.message
    assert "GET /api/dcv/session_sharing/users/search" in check.details["missing_from_scope_document"]


def test_batch_commands_count_only_when_the_front_door_is_in_use():
    scope = full_scope()
    for path in [p for p in scope["allow"] if p.startswith("/api/containers/batch")]:
        del scope["allow"][path]
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions=scope)})
    drift = run(make_doctor(routes=routes))["token.scope"]  # scope document drift only
    assert drift.status == "warn" and "predates the current scope document" in drift.message
    check = run(make_doctor(routes=routes, batch={"default_queue": "pai-dev-gpu"}))["token.scope"]
    assert check.status == "warn" and "batch submit" in check.message


def test_command_modules_can_declare_their_endpoints(monkeypatch):
    monkeypatch.setitem(sys.modules, "pai.edh.cmd_zz_example",
                        types.SimpleNamespace(REQUIRED_SCOPES={"example run": [("get", "/api/example")]}))
    assert doctor_mod.command_scopes()["example run"] == [("GET", "/api/example")]
    check = run(make_doctor())["token.scope"]
    assert check.status == "warn" and "example run (GET /api/example)" in check.message


def test_scope_rules_match_edh():
    assert doctor_mod.path_matches("/api/user/tokens/4/renew", "/api/user/tokens/*")
    assert not doctor_mod.path_matches("/api/user/tokens", "/api/user/tokens/*")
    assert not doctor_mod.scope_allows({"allow": {"/api/x": ["GET"]}, "deny": {"/api/x": ["*"]}}, "GET", "/api/x")
    assert doctor_mod.scope_allows({"allow": {"/api/x": ["*"]}}, "DELETE", "/api/x")
    assert doctor_mod.scope_allows({"allow": {"/api/x": ["get"]}}, "GET", "/api/x")
    assert not doctor_mod.scope_allows({"allow": {"/api/x": ["GET"]}}, "POST", "/api/x")
    assert not doctor_mod.scope_allows(None, "GET", "/api/x")
    assert doctor_mod.scope_allows(full_scope(), "POST", "/api/user/tokens/{id}/renew")
    assert not doctor_mod.scope_allows(full_scope(), "POST", "/api/user/tokens")


# --------------------------------------------------------------------------------------------------- catalog

def test_no_pai_stack_visible_fails():
    data = fx("resources_permissions__ok.json")
    data["response"]["body"]["message"]["software_stacks"] = data["response"]["body"]["message"]["software_stacks"][:1]
    checks = run(make_doctor(routes=healthy_routes(**{"/api/user/resources_permissions": data})))
    assert checks["catalog.stack"].status == "fail" and "Ubuntu 24.04" in checks["catalog.stack"].message
    assert checks["catalog.profile"].status == "skip"


@pytest.mark.parametrize("stack_id, status", [(7, "pass"), ("pai-isaacsim6", "pass"), (99, "fail")])
def test_the_configured_stack_must_be_visible(stack_id, status):
    assert run(make_doctor(software_stack_id=stack_id))["catalog.stack"].status == status


def test_a_stack_shared_cluster_wide_warns():
    routes = healthy_routes(**{"/api/user/resources_permissions": stack_answer(lambda s: s.update(share_scope=None))})
    assert run(make_doctor(routes=routes))["catalog.stack"].status == "warn"


@pytest.mark.parametrize("overrides, status, text", [
    ({"instance_type": "g7.8xlarge"}, "fail", "not in profile pai-gpu-g6e"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-99999999999999999",
                   "instance_type": "g6e.4xlarge"}}, "fail", "not one of the profile's subnets"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
                   "instance_type": "g6e.16xlarge"}}, "fail", "reserved instance type g6e.16xlarge"),
    ({"fallback_instance_types": ("g6e.8xlarge", "g7.8xlarge")}, "warn", "capacity fallback skips g7.8xlarge"),
])
def test_profile_checks(overrides, status, text):
    check = run(make_doctor(**overrides))["catalog.profile"]
    assert check.status == status and text in check.message, check.message


def test_a_profile_with_multi_gpu_sizes_warns():
    def widen(stack):
        stack["profile"]["allowed_instance_types"] = json.dumps({"x86_64": ["g6e.4xlarge", "g6e.8xlarge", "g6e.12xlarge"]})

    check = run(make_doctor(routes=healthy_routes(**{"/api/user/resources_permissions": stack_answer(widen)})))
    assert check["catalog.profile"].status == "warn" and "g6e.12xlarge" in check["catalog.profile"].message


def test_project_and_budget_link():
    assert run(make_doctor(project="other"))["catalog.project"].status == "fail"
    no_budget = stack_answer(lambda s: s.update(allowed_aws_budgets=[None]))
    assert run(make_doctor(routes=healthy_routes(**{"/api/user/resources_permissions": no_budget})))[
        "catalog.project"].status == "warn"


@pytest.mark.parametrize("usage, status", [(31.25, "pass"), (85, "warn"), (100, "fail")])
def test_budget_usage(usage, status):
    data = fx("budget__ok.json")
    data["response"]["body"]["message"]["usage_pct"] = usage
    assert run(make_doctor(routes=healthy_routes(**{"/api/cost_management/budget": data})))[
        "budget.desktop"].status == status


def test_budget_of_a_missing_project_fails():
    routes = healthy_routes(**{"/api/cost_management/budget": fx("budget__project_not_found.json")})
    check = run(make_doctor(routes=routes))["budget.desktop"]
    assert check.status == "fail" and "not found" in check.message


def test_a_project_without_budget_warns():
    routes = healthy_routes(**{"/api/cost_management/budget": answer({"budget_exist": False, "usage_pct": 0})})
    assert run(make_doctor(routes=routes))["budget.desktop"].status == "warn"


# --------------------------------------------------------------------------------------------------- self-service stack, PAI GPU stack and profile

EDH_INSTALLER = "SOCA_DEFAULT_INSTALLER"
PAI_GPU_TYPES = ["g6e.xlarge", "g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge", "g6e.16xlarge", "g7.2xlarge",
                 "g7.4xlarge", "g7.8xlarge"]


def catalog_answer(*stacks) -> dict:
    data = fx("resources_permissions__ok.json")
    data["response"]["body"]["message"]["software_stacks"] = list(stacks)
    return data


def edh_default_stack(stack_id=16, base_os="ubuntu2404", arch="x86_64", projects=("pai",), types=None):
    """One of the stacks that EDH's installer seeds, as EDH's per-user view lists it (placeholders only)."""
    return {"id": stack_id, "stack_name": "Ubuntu 24.04", "ami_arch": arch, "ami_base_os": base_os,
            "ami_root_disk_size": 0, "is_active": True, "created_by": EDH_INSTALLER, "share_scope": "cluster",
            "allowed_projects": list(projects), "allowed_aws_budgets": ["pai-dev-edh-desktops"],
            "profile": {"id": 1, "profile_name": "default", "created_by": EDH_INSTALLER, "max_root_size": 1000,
                        "allowed_instance_types": json.dumps({arch: list(types or ["m7i.xlarge", "g6e.4xlarge",
                                                                                   "g6e.8xlarge", "g7.8xlarge"])}),
                        "allowed_subnet_ids": "subnet-44444444444444444,subnet-55555555555555555"}}


def pai_gpu_stack(stack_id=51, name="pai-ubuntu2404", types=None, profile="pai-gpu", base_os="ubuntu2404"):
    stack = copy.deepcopy(fx("resources_permissions__ok.json")["response"]["body"]["message"]["software_stacks"][1])
    stack.update(id=stack_id, stack_name=name, ami_base_os=base_os)
    stack["profile"].update(profile_name=profile, allowed_instance_types=json.dumps(
        {"x86_64": list(types or PAI_GPU_TYPES)}))
    return stack


def test_without_a_pai_stack_desktops_use_edhs_default_ubuntu_2404_stack():
    others = [edh_default_stack(15, base_os="ubuntu2204"), edh_default_stack(8, arch="arm64")]
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(*others, edh_default_stack())})
    checks = run(make_doctor(routes=routes))
    stack = checks["catalog.stack"]
    assert stack.status == "pass", stack.message
    assert stack.details["id"] == 16 and stack.details["edh_default"] is True and "self-service" in stack.message
    assert "shared with anyone in the cluster" in stack.message  # EDH's default share scope: a note, no warning
    assert checks["catalog.gpu-stack"].status == "skip" and "optional" in checks["catalog.gpu-stack"].message
    assert checks["catalog.gpu-profile"].status == "pass"  # EDH's default profile offers g6e and g7 single-GPU sizes
    assert checks["catalog.project"].status == "pass"


def test_edhs_default_stack_outside_the_pai_project_points_to_the_one_time_setup():
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(
        edh_default_stack(projects=("default",)))})
    checks = run(make_doctor(routes=routes))
    assert checks["catalog.stack"].status == "pass"
    project = checks["catalog.project"]
    assert project.status == "fail" and "OP-C4.1" in project.remediation and "pai edh init" in project.remediation
    assert checks["budget.desktop"].status == "skip" and "catalog.project" in checks["budget.desktop"].message


def test_edhs_default_profile_with_whole_families_warns_only_about_configured_multi_gpu_types():
    types = ["m7i.xlarge", "g6e.4xlarge", "g6e.8xlarge", "g6e.12xlarge", "g7.8xlarge"]  # g6e.12xlarge: 4 GPUs
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(edh_default_stack(types=types))})
    assert run(make_doctor(routes=routes))["catalog.profile"].status == "pass", "EDH's own profile: users pick"
    check = run(make_doctor(routes=routes, fallback_instance_types=("g6e.12xlarge",)))["catalog.profile"]
    assert check.status == "fail" and "more than one GPU: g6e.12xlarge" in check.message


def test_neither_a_pai_gpu_stack_nor_edhs_default_stack_fails_with_the_one_time_setup_step():
    stray = edh_default_stack(base_os="rocky9")
    checks = run(make_doctor(routes=healthy_routes(**{"/api/user/resources_permissions": catalog_answer(stray)})))
    check = checks["catalog.stack"]
    assert check.status == "fail" and "OP-C4.1" in check.remediation and "edh.softwareStackId" in check.remediation
    assert checks["catalog.profile"].status == "skip" and checks["catalog.gpu-profile"].status == "skip"


def test_several_fitting_pai_gpu_stacks_warn_that_desktop_create_asks_for_the_stack():
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(
        pai_gpu_stack(51), pai_gpu_stack(52, "pai-isaacsim6"), edh_default_stack())})
    check = run(make_doctor(routes=routes))["catalog.stack"]
    assert check.status == "warn" and "--stack" in check.message
    assert "pai config set edh.softwareStackId" in check.remediation
    assert run(make_doctor(routes=routes, software_stack_id=52))["catalog.stack"].status == "pass"


def test_a_pai_gpu_stack_with_the_pai_gpu_profile_passes_and_wins_over_edhs_default():
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(edh_default_stack(),
                                                                                 pai_gpu_stack())})
    checks = run(make_doctor(routes=routes))
    assert checks["catalog.stack"].details["id"] == 51 and checks["catalog.stack"].status == "pass"
    assert checks["catalog.gpu-stack"].status == "pass" and "pai-ubuntu2404 (id 51)" in checks["catalog.gpu-stack"].message
    profile = checks["catalog.gpu-profile"]
    assert profile.status == "pass", profile.message
    assert profile.details["pai_gpu_profile"] is True
    assert profile.details["single_gpu"]["g7"] == ["g7.2xlarge", "g7.4xlarge", "g7.8xlarge"]
    assert profile.details["single_gpu"]["g6e"][0] == "g6e.xlarge" and "g6e.16xlarge" in profile.details["single_gpu"]["g6e"]


def test_a_pai_gpu_profile_without_g7_warns_with_the_stack_create_command():
    check = run(make_doctor())["catalog.gpu-profile"]  # the fixture's older profile pai-gpu-g6e: g6e only
    assert check.status == "warn" and "no single-GPU g7 size" in check.message
    assert "pai edh admin stack create" in check.remediation


def test_multi_gpu_sizes_in_the_gpu_profile_are_reported():
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(
        pai_gpu_stack(types=PAI_GPU_TYPES + ["g6e.12xlarge", "g7.48xlarge"]))})
    checks = run(make_doctor(routes=routes))
    assert checks["catalog.gpu-profile"].status == "pass"
    assert checks["catalog.gpu-profile"].details["multi_gpu"] == ["g6e.12xlarge", "g7.48xlarge"]
    assert checks["catalog.profile"].status == "warn" and "multi-GPU" in checks["catalog.profile"].message


def test_a_pai_stack_that_is_not_ubuntu_2404_x86_64_warns():
    routes = healthy_routes(**{"/api/user/resources_permissions": catalog_answer(
        pai_gpu_stack(61, "pai-old", base_os="ubuntu2204"), edh_default_stack())})
    checks = run(make_doctor(routes=routes))
    gpu = checks["catalog.gpu-stack"]
    assert gpu.status == "warn" and "pai-old" in gpu.message and "--from-base ubuntu2404" in gpu.remediation
    assert checks["catalog.stack"].details["id"] == 16, "desktop create would use EDH's default stack"


# --------------------------------------------------------------------------------------------------- team settings (pai edh init)

def team(**overrides) -> dict:
    values = dict(edh_version="26.11.0", vpc_id="vpc-11111111111111111", region="us-east-2",
                  desktop_subnets=({"id": "subnet-44444444444444444", "az": "us-east-2a", "az_id": "use2-az1"},
                                   {"id": "subnet-55555555555555555", "az": "us-east-2b", "az_id": "use2-az2"},
                                   {"id": "subnet-66666666666666666", "az": "us-east-2c", "az_id": "use2-az3"}))
    values.update(overrides)
    return values


def test_without_init_settings_the_team_check_is_skipped_with_the_init_command():
    check = run(make_doctor())["cfg.team"]
    assert check.status == "skip" and "pai edh init" in check.remediation


def test_init_settings_pass_and_match_edhs_record():
    doctor = make_doctor(aws=FakeSession(), **team())
    checks = run(doctor, aws=True)
    assert checks["cfg.team"].status == "pass" and "3 desktop subnet(s)" in checks["cfg.team"].message
    assert checks["edh.team"].status == "pass", checks["edh.team"].message
    assert checks["edh.version"].status == "pass"


@pytest.mark.parametrize("overrides, status, text", [
    ({"desktop_subnets": ({"id": "subnet-44444444444444444", "az": "us-east-2a"},)}, "warn", "without an AZ ID"),
    ({"vpc_id": "not-a-vpc"}, "fail", "is not a VPC id"),
    ({"reserved": {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-99999999999999999",
                   "instance_type": "g6e.4xlarge"}}, "fail", "not one of EDH's desktop subnets"),
    ({"region": None}, "warn", "AWS Region is set in edh.region"),
])
def test_init_settings_are_checked_locally(overrides, status, text):
    check = run(make_doctor(**team(**overrides)))["cfg.team"]
    assert check.status == status and text in check.message, check.message


@pytest.mark.parametrize("overrides, status, text", [
    ({"vpc_id": "vpc-22222222222222222"}, "fail", "belong to another cluster"),
    ({"desktop_subnets": ({"id": "subnet-44444444444444444", "az_id": "use2-az1"},
                          {"id": "subnet-77777777777777777", "az_id": "use2-az2"})}, "warn", "differ from EDH's"),
])
def test_init_settings_against_edhs_record(overrides, status, text):
    check = run(make_doctor(aws=FakeSession(), **team(**overrides)), aws=True)["edh.team"]
    assert check.status == status and text in check.message, check.message
    assert "pai edh init" in check.remediation


def test_an_edh_upgrade_after_init_warns_to_run_init_again():
    check = run(make_doctor(edh_version="26.10.0"))["edh.version"]
    assert check.status == "warn" and "26.10.0" in check.message and "pai edh init" in check.remediation


# --------------------------------------------------------------------------------------------------- desktops

def test_desktop_limit_and_always_on_schedules_warn():
    doctor = make_doctor(routes=healthy_routes(**{"/api/dcv/virtual_desktops/list": fx("list__four_desktops.json")}))
    check = run(doctor)["desktops.active"]
    assert check.status == "warn"
    assert "4 Linux desktops" in check.message and "isaac03" in check.message
    assert check.details["availability"] == {"workday": 2, "on-demand": 1, "always": 1}


# --------------------------------------------------------------------------------------------------- Batch front door

def test_batch_not_configured_and_not_set_up_is_skipped():
    routes = healthy_routes(**{"/api/containers/batch/job_queue": fx("job_queue__edh_default.json"),
                               "/api/containers/batch/job_definition": fx("job_definition__edh_default.json")})
    checks = run(make_doctor(routes=routes))
    assert checks["batch.queues"].status == "skip" and "batch.definitions" not in checks
    assert checks["edh.version"].status == "pass"  # read from EDH's own Batch resources


def test_batch_default_queue_must_be_visible():
    routes = healthy_routes(**{"/api/containers/batch/job_queue": fx("job_queue__edh_default.json")})
    check = run(make_doctor(routes=routes, batch={"default_queue": "pai-dev-gpu"}))["batch.queues"]
    assert check.status == "fail" and "OP-I2" in check.remediation


def test_multi_node_definitions_visible_to_edh_fail():
    routes = healthy_routes(**{"/api/containers/batch/job_definition": fx("job_definition__with_pai.json")})
    check = run(make_doctor(routes=routes, batch={"default_queue": "pai-dev-gpu"}))["batch.definitions"]
    assert check.status == "fail" and "pai-dev-mnp" in check.message


@pytest.mark.parametrize("batch, status", [({"default_queue": "pai-dev-gpu"}, "fail"), (None, "skip")])
def test_batch_feature_denied(batch, status):
    denied = fx("batch__feature_denied.json")
    routes = healthy_routes(**{"/api/containers/batch/job_queue": denied, "/api/containers/batch/job_definition": denied})
    check = run(make_doctor(routes=routes, batch=batch))["batch.queues"]
    assert check.status == status and "not enabled for you" in check.message
    if status == "fail":
        assert "OP-C5" in check.remediation


def test_batch_configured_but_out_of_scope_fails():
    scope = full_scope()
    del scope["allow"]["/api/containers/batch/job_queue"]
    routes = healthy_routes(**{"/api/user/tokens": tokens_answer(permissions=scope)})
    assert run(make_doctor(routes=routes, batch={"name_prefix": "pai-dev-"}))["batch.queues"].status == "fail"


# --------------------------------------------------------------------------------------------------- release

def test_an_untested_release_warns():
    data = fx("job_queue__with_pai.json")
    data["response"]["body"]["message"][0]["tags"]["edh:Version"] = "26.8.0"
    check = run(make_doctor(routes=healthy_routes(**{"/api/containers/batch/job_queue": data})))["edh.version"]
    assert check.status == "warn" and "tested with EDH 26.11.0" in check.message


def test_release_unknown_without_batch_access_points_to_aws():
    scope = full_scope()
    for path in [p for p in scope["allow"] if p.startswith("/api/containers/batch")]:
        del scope["allow"][path]
    check = run(make_doctor(routes=healthy_routes(**{"/api/user/tokens": tokens_answer(permissions=scope)})))["edh.version"]
    assert check.status == "skip" and "--aws" in check.remediation


# --------------------------------------------------------------------------------------------------- AWS

def test_aws_checks_pass_on_a_protected_cluster_and_only_read():
    session = FakeSession()
    doctor = make_doctor(aws=session, reserved={"capacity_reservation_id": "cr-22222222222222222",
                                                "subnet_id": "subnet-55555555555555555", "instance_type": "g6e.4xlarge"})
    checks = run(doctor, aws=True)
    assert not doctor.failed, [c.as_dict() for c in doctor.checks if c.status == "fail"]
    for key in ("aws.identity", "edh.ready", "edh.account-region", "edh.high-scale", "edh.endpoint", "edh.version",
                "iam.guardrail", "iam.desktop-reservations", "capacity.targeted", "capacity.reserved", "network.bpa"):
        assert checks[key].status == "pass", (key, checks[key].message)
    assert checks["edh.version"].details["source"] == "ssm"
    assert "portal" in checks["network.bpa"].message and "DCV gateway" in checks["network.bpa"].message
    assert all(op.startswith(READ_ONLY_PREFIXES) for _, op, _ in session.calls)


def test_missing_guardrail_fails_with_the_bundle_step():
    session = FakeSession(overrides={("iam", "simulate_principal_policy"): lambda **kw: fx("aws_cluster.json")[
        "simulate_allowed"]})
    check = run(make_doctor(aws=session), aws=True)["iam.guardrail"]
    assert check.status == "fail" and "OP-I1" in check.remediation
    assert "ec2:TerminateInstances" in check.message


def test_a_service_control_policy_also_satisfies_the_guardrail():
    def scp(**kwargs):
        result = _simulate(fx("aws_cluster.json"), **kwargs)
        for item in result["EvaluationResults"]:
            if item["EvalDecision"] == "explicitDeny":
                item.update(MatchedStatements=[], OrganizationsDecisionDetail={"AllowedByOrganizations": False})
        return result

    check = run(make_doctor(aws=FakeSession(overrides={("iam", "simulate_principal_policy"): scp})), aws=True)["iam.guardrail"]
    assert check.status == "pass" and "service control policy" in check.message


def test_a_deny_that_also_blocks_the_control_case_warns():
    def deny_all(**kwargs):
        result = _simulate(fx("aws_cluster.json"), **kwargs)
        for item in result["EvaluationResults"]:
            item["EvalDecision"] = "explicitDeny"
        return result

    check = run(make_doctor(aws=FakeSession(overrides={("iam", "simulate_principal_policy"): deny_all})), aws=True)
    assert check["iam.guardrail"].status == "warn"


@pytest.mark.parametrize("attached, list_error, status", [
    (True, None, "pass"), (False, None, "fail"), (None, "AccessDenied", "skip")])
def test_guardrail_by_attachment_list_when_simulation_is_not_allowed(attached, list_error, status):
    data = fx("aws_cluster.json")

    def attachments(RoleName, Marker=None):
        if list_error:
            raise client_error(list_error, "ListAttachedRolePolicies")
        names = data["controller_attached_policies"] + ([data["guardrail_policy_name"]] if attached else [])
        return {"AttachedPolicies": [{"PolicyName": n} for n in names], "IsTruncated": False}

    session = FakeSession(data, overrides={("iam", "simulate_principal_policy"): client_error("AccessDenied"),
                                           ("iam", "list_attached_role_policies"): attachments})
    check = run(make_doctor(aws=session), aws=True)["iam.guardrail"]
    assert check.status == status, check.message


def test_extra_edh_roles_without_the_guardrail_warn():
    data = fx("aws_cluster.json")

    def attachments(RoleName, Marker=None):
        names = data["controller_attached_policies"]
        if RoleName.endswith("ControllerRole-EXAMPLE"):
            names = names + [data["guardrail_policy_name"]]
        elif RoleName.endswith("VdiPoolReconcilerRole"):
            raise client_error("NoSuchEntity", "ListAttachedRolePolicies")
        return {"AttachedPolicies": [{"PolicyName": n} for n in names], "IsTruncated": False}

    check = run(make_doctor(aws=FakeSession(data, overrides={("iam", "list_attached_role_policies"): attachments})),
                aws=True)["iam.guardrail-lambdas"]
    assert check.status == "warn" and "edh-example-DcvPlacementRole" in check.message


def test_the_spot_interruption_capture_role_is_recommended_for_the_guardrail():
    data = fx("aws_cluster.json")
    capture = "edh-example-edhexampleSpotInterruptionCap-EXAMPLE"

    def attachments(RoleName, Marker=None):
        names = list(data["controller_attached_policies"])
        if RoleName != capture:
            names.append(data["guardrail_policy_name"])
        return {"AttachedPolicies": [{"PolicyName": n} for n in names], "IsTruncated": False}

    session = FakeSession(data, overrides={
        ("iam", "list_attached_role_policies"): attachments,
        ("lambda", "get_function_configuration"): {"Role": f"arn:aws:iam::111122223333:role/{capture}"}})
    check = run(make_doctor(aws=session), aws=True)["iam.guardrail-lambdas"]
    assert check.status == "warn" and capture in check.message and "image rights" in check.remediation
    assert ("lambda", "get_function_configuration", {"FunctionName": "edh-example-SpotInterruptionCapture"}) \
        in session.calls


@pytest.mark.parametrize("changes, key, status", [
    ({"/edh/edh-example/configuration/Version": "26.8.0"}, "edh.version", "warn"),
    ({"/edh/edh-example/configuration/Region": "eu-west-1"}, "edh.account-region", "fail"),
    ({"/edh/edh-example/configuration/AWSAccountId": "123456789012"}, "edh.account-region", "fail"),
    ({"/edh/edh-example/cdk_completed": "false"}, "edh.ready", "fail"),
    ({"/edh/edh-example/dcv/high_scale_enabled": "false"}, "edh.high-scale", "warn"),
    ({"/edh/edh-example/configuration/LoadBalancerDNSName": "other.example.com"}, "edh.endpoint", "warn"),
])
def test_ssm_parameters(changes, key, status):
    data = fx("aws_cluster.json")
    data["ssm_parameters"].update(changes)
    assert run(make_doctor(aws=FakeSession(data)), aws=True)[key].status == status


def test_no_edh_parameters_in_this_account_and_region():
    data = fx("aws_cluster.json")
    data["ssm_parameters"] = {}
    checks = run(make_doctor(aws=FakeSession(data)), aws=True)
    assert checks["edh.ready"].status == "fail"
    assert checks["edh.account-region"].status == "skip" and checks["iam.guardrail"].status == "skip"


def test_ssm_access_denied_is_a_skip_with_the_missing_action():
    session = FakeSession(overrides={("ssm", "get_parameters"): client_error("AccessDeniedException")})
    check = run(make_doctor(aws=session), aws=True)["edh.ready"]
    assert check.status == "skip" and "ssm:GetParameters" in check.remediation


def test_no_aws_credentials():
    def broken():
        raise RuntimeError("Unable to locate credentials")

    checks = run(make_doctor(aws=broken), aws=True)
    assert checks["aws.identity"].status == "fail"
    assert checks["iam.guardrail"].status == "skip" and checks["network.bpa"].status == "skip"


def test_an_instance_role_identity_warns():
    data = fx("aws_cluster.json")
    data["sts_get_caller_identity"]["Arn"] = ("arn:aws:sts::111122223333:assumed-role/edh-example-VdiNodeRole/"
                                              "i-0123456789abcdef0")
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["aws.identity"]
    assert check.status == "warn" and "pai edh batch submit" in check.remediation


def test_an_open_pai_reservation_fails():
    data = fx("aws_cluster.json")
    data["capacity_reservations"][0]["InstanceMatchCriteria"] = "open"
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["capacity.targeted"]
    assert check.status == "fail" and "cr-22222222222222222" in check.message


@pytest.mark.parametrize("changes, reserved, status, text", [
    ({"EndDate": "2026-12-01T00:00:00Z", "State": "expired"}, {}, "fail", "ended"),
    ({"EndDate": "2026-12-23T00:00:00Z"}, {}, "warn", "ends in"),
    ({"Tags": []}, {}, "fail", "pai:protected"),
    ({"InstanceMatchCriteria": "open"}, {}, "fail", "not targeted"),
    ({}, {"subnet_id": "subnet-44444444444444444"}, "fail", "us-east-2a"),
    ({}, {"subnet_id": "subnet-99999999999999999"}, "fail", "does not exist"),
    ({"AvailableInstanceCount": 0}, {}, "warn", "in use"),
    ({}, {"ends_at": "2027-02-28T00:00:00Z"}, "warn", "differs"),
])
def test_reserved_capacity(changes, reserved, status, text):
    data = fx("aws_cluster.json")
    data["capacity_reservations"][0].update(changes)
    block = {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
             "instance_type": "g6e.4xlarge", "ends_at": "2027-06-30T00:00:00Z"}
    block.update(reserved)
    check = run(make_doctor(aws=FakeSession(data), reserved=block), aws=True)["capacity.reserved"]
    assert check.status == status and text in check.message, check.message


@pytest.mark.parametrize("tags, text", [
    ([{"Key": "pai:protected", "Value": "true"}], "pai:capacity-use=edh-desktops"),
    ([{"Key": "pai:protected", "Value": "true"}, {"Key": "pai:capacity-use", "Value": "edh-desktops"},
      {"Key": "edh:ClusterId", "Value": "edh-example"}], "EDH created it"),
])
def test_a_desktop_reservation_needs_both_pai_tags_and_pai_ownership(tags, text):
    data = fx("aws_cluster.json")
    data["capacity_reservations"][0]["Tags"] = tags
    block = {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
             "instance_type": "g6e.4xlarge"}
    check = run(make_doctor(aws=FakeSession(data), reserved=block), aws=True)["capacity.reserved"]
    assert check.status == "fail" and text in check.message, check.message
    assert "pai:capacity-use=edh-desktops" in check.remediation


def test_a_desktop_reservation_without_the_protected_tag_warns():
    data = fx("aws_cluster.json")
    data["capacity_reservations"].append(dict(copy.deepcopy(data["capacity_reservations"][0]),
                                              CapacityReservationId="cr-44444444444444444",
                                              Tags=[{"Key": "pai:capacity-use", "Value": "edh-desktops"}]))
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["capacity.targeted"]
    assert check.status == "warn" and "cr-44444444444444444" in check.message
    assert check.details["desktop_reservations"] == ["cr-22222222222222222"]


def test_the_reserved_desktop_exemption_is_simulated_when_reserved_desktops_are_configured():
    block = {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
             "instance_type": "g6e.4xlarge"}
    session = FakeSession()
    check = run(make_doctor(aws=session, reserved=block), aws=True)["iam.desktop-reservations"]
    assert check.status == "pass", check.message
    assert check.details["launch_with_desktop_tag"] == "allowed"
    assert check.details["launch_without_desktop_tag"] == "explicitDeny"
    simulated = [p["ContextEntries"] for svc, op, p in session.calls if op == "simulate_principal_policy"]
    assert any({"ContextKeyName": "aws:ResourceTag/pai:capacity-use", "ContextKeyValues": ["edh-desktops"],
                "ContextKeyType": "string"} in entries for entries in simulated)
    without = run(make_doctor(aws=FakeSession()), aws=True)
    assert "iam.desktop-reservations" not in without, "only teams with reserved desktops need the exemption"


def test_a_guardrail_revision_without_the_desktop_exemption_fails():
    data = fx("aws_cluster.json")
    data["guardrail_without_desktop_exemption"] = True
    block = {"capacity_reservation_id": "cr-22222222222222222", "subnet_id": "subnet-55555555555555555",
             "instance_type": "g6e.4xlarge"}
    check = run(make_doctor(aws=FakeSession(data), reserved=block), aws=True)["iam.desktop-reservations"]
    assert check.status == "fail" and "no desktop exemption" in check.message and "OP-I1" in check.remediation


def test_a_reservation_that_does_not_exist_fails():
    block = {"capacity_reservation_id": "cr-33333333333333333", "subnet_id": "subnet-55555555555555555",
             "instance_type": "g6e.4xlarge"}
    check = run(make_doctor(aws=FakeSession(), reserved=block), aws=True)["capacity.reserved"]
    assert check.status == "fail" and "does not exist" in check.message


def test_block_public_access_off_passes():
    data = fx("aws_cluster.json")
    data["bpa_options"]["InternetGatewayBlockMode"] = "off"
    assert run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"].status == "pass"


def test_block_public_access_without_exclusion_for_the_gateway_subnet_fails():
    data = fx("aws_cluster.json")
    data["bpa_exclusions"] = [e for e in data["bpa_exclusions"] if not e["ResourceArn"].endswith("subnet-22222222222222222")]
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"]
    assert check.status == "fail"
    assert "DCV gateway" in check.message and "portal" in check.message and "subnet-22222222222222222" in check.message
    assert "OP-N10" in check.remediation and "EDH administrator" in check.remediation and "--subnet-id" in check.remediation
    assert "operator" not in check.remediation.lower(), "there is no ongoing operator role, only the one-time setup"


def test_block_public_access_when_exclusions_are_not_allowed():
    data = fx("aws_cluster.json")
    data["bpa_exclusions"] = []
    data["bpa_options"]["ExclusionsAllowed"] = "not-allowed"
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"]
    assert check.status == "fail" and "private network" in check.remediation
    assert "create-vpc-block-public-access-exclusion" not in check.remediation


def test_a_vpc_wide_exclusion_warns():
    data = fx("aws_cluster.json")
    data["bpa_exclusions"].append({"ExclusionId": "vpcbpa-exclude-44444444444444444",
                                   "InternetGatewayExclusionMode": "allow-bidirectional", "State": "create-complete",
                                   "ResourceArn": "arn:aws:ec2:us-east-2:111122223333:vpc/vpc-11111111111111111"})
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"]
    assert check.status == "warn" and "VPC-wide" in check.message


def test_an_excluded_pai_subnet_warns():
    data = fx("aws_cluster.json")
    data["pai_subnets"] = [{"SubnetId": "subnet-77777777777777777", "VpcId": "vpc-11111111111111111"}]
    data["bpa_exclusions"].append({"ExclusionId": "vpcbpa-exclude-77777777777777777",
                                   "InternetGatewayExclusionMode": "allow-egress", "State": "create-complete",
                                   "ResourceArn": "arn:aws:ec2:us-east-2:111122223333:subnet/subnet-77777777777777777"})
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"]
    assert check.status == "warn" and "subnet-77777777777777777" in check.message


@pytest.mark.parametrize("nat_subnet, status", [("subnet-11111111111111111", "pass"),
                                                ("subnet-77777777777777777", "fail")])
def test_bidirectional_block_also_needs_the_nat_subnet(nat_subnet, status):
    data = fx("aws_cluster.json")
    data["bpa_options"]["InternetGatewayBlockMode"] = "block-bidirectional"
    data["nat_gateways"][0]["SubnetId"] = nat_subnet
    check = run(make_doctor(aws=FakeSession(data)), aws=True)["network.bpa"]
    assert check.status == status, check.message


def test_block_public_access_unreadable_is_a_skip():
    session = FakeSession(overrides={("ec2", "describe_vpc_block_public_access_options"):
                                     client_error("UnauthorizedOperation")})
    assert run(make_doctor(aws=session), aws=True)["network.bpa"].status == "skip"


# --------------------------------------------------------------------------------------------------- command line

def _obj(doctor_routes=None, **settings_overrides):
    return {"settings": settings(**settings_overrides), "store": FakeStore(record()),
            "client": FakeClient(doctor_routes or healthy_routes()), "probes": FakeProbes()}


def test_cli_json_envelope_and_exit_codes(monkeypatch):
    monkeypatch.setattr(doctor_mod.Doctor, "__init__", _with_fixed_now(doctor_mod.Doctor.__init__))
    group = click.Group(name="edh")
    doctor_mod.register(group)
    result = CliRunner().invoke(group, ["doctor", "--json"], obj=_obj())
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "doctor" and doc["ok"] is True
    assert doc["error"] is None and doc["data"]["counts"]["fail"] == 0
    assert {c["key"] for c in doc["data"]["checks"]} >= {"token.server", "token.scope", "catalog.stack"}

    failing = _obj()
    failing["store"] = FakeStore(None)
    result = CliRunner().invoke(group, ["doctor"], obj=dict(failing, json=True))
    assert result.exit_code == doctor_mod.EXIT_CHECKS_FAILED == 9
    doc = json.loads(result.stdout)
    assert doc["ok"] is False and doc["error"]["code"] == "checks-failed" and doc["error"]["exit"] == 9
    assert TOKEN not in result.output


def test_cli_text_output(monkeypatch):
    monkeypatch.setattr(doctor_mod.Doctor, "__init__", _with_fixed_now(doctor_mod.Doctor.__init__))
    group = click.Group(name="edh")
    doctor_mod.register(group)
    result = CliRunner().invoke(group, ["doctor"], obj=_obj())
    assert result.exit_code == 0, result.output
    assert "[PASS] token.server" in result.output and "Summary:" in result.output


def _with_fixed_now(init):
    def wrapper(self, *args, **kwargs):
        kwargs.setdefault("now", NOW)
        init(self, *args, **kwargs)
    return wrapper


def test_the_edh_group_discovers_the_doctor():
    from pai.commands import edh as edh_cmd

    assert "cmd_doctor" in edh_cmd._subcommand_modules()
    group = click.Group(name="edh")
    doctor_mod.register(group)
    assert "doctor" in group.commands


def test_importing_the_doctor_loads_no_aws_sdk():
    code = "import sys, pai.edh.cmd_doctor; sys.exit(1 if 'boto3' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0


def test_scrub_removes_tokens_and_credentials():
    text = doctor_mod.scrub(f"token={TOKEN} and edh_{'A' * 48} and https://x/?authToken=abc#d")
    assert TOKEN not in text and "A" * 48 not in text and "authToken=abc" not in text


# --------------------------------------------------------------------------------------------------- pai doctor

def test_edh_configured_detection(monkeypatch, tmp_path):
    from pai import config as pai_config

    monkeypatch.setattr(pai_config, "get", lambda key, default=None: {"clusterId": "", "endpoint": ""})
    state = tmp_path / "state-dir"
    assert doctor_mod.edh_configured({"PAI_EDH_STATE_DIR": str(state)}) is False
    assert doctor_mod.edh_configured({"PAI_EDH_ENDPOINT": "https://portal.edh.example.com"}) is True
    state.mkdir()
    (state / "edh-example.json").write_text("{}")
    assert doctor_mod.edh_configured({"PAI_EDH_STATE_DIR": str(state)}) is True
    monkeypatch.setattr(pai_config, "get", lambda key, default=None: {"clusterId": "edh-example"})
    assert doctor_mod.edh_configured({"PAI_EDH_STATE_DIR": str(tmp_path / "none")}) is True


def test_pai_doctor_section_prints_the_edh_checks(capsys):
    assert doctor_mod.pai_doctor_section(
        "arn:aws:sts::111122223333:assumed-role/edh-example-VdiNodeRole/i-0123456789abcdef0", make_doctor())
    out = capsys.readouterr()
    text = out.out + out.err
    assert "[PASS] token.server" in text and "instance role" in text and "pai edh doctor --aws" in text
    assert not doctor_mod.pai_doctor_section(None, make_doctor(store=FakeStore(None)))


def _fake_boto3_client(*args, **kwargs):
    class _Denied:
        def __getattr__(self, name):
            def call(**params):
                raise client_error("ExpiredToken", name)
            return call
    return _Denied()


def test_pai_doctor_runs_the_edh_section_only_when_configured(monkeypatch):
    from pai.commands import doctor as pai_doctor

    monkeypatch.setattr(pai_doctor.boto3, "client", _fake_boto3_client)
    monkeypatch.setattr(doctor_mod, "edh_configured", lambda: False)
    result = CliRunner().invoke(pai_doctor.doctor, [])
    assert "[EDH]" not in result.output

    monkeypatch.setattr(doctor_mod, "edh_configured", lambda: True)
    monkeypatch.setattr(doctor_mod, "build_doctor", lambda *a, **k: make_doctor())
    result = CliRunner().invoke(pai_doctor.doctor, [])
    assert "[EDH] Checking the EDH integration" in result.output and "token.server" in result.output


def test_a_broken_edh_section_warns_without_hiding_the_rest(monkeypatch, capsys):
    from pai.commands import doctor as pai_doctor

    monkeypatch.setattr(doctor_mod, "edh_configured", lambda: True)

    def boom(*args, **kwargs):
        raise RuntimeError(f"unexpected {TOKEN}")

    monkeypatch.setattr(doctor_mod, "pai_doctor_section", boom)
    assert pai_doctor._edh_section(None) is False  # for information; `pai doctor` does not count it
    out = capsys.readouterr()
    assert "EDH checks could not run" in out.out + out.err and TOKEN not in out.out + out.err
    monkeypatch.setattr(doctor_mod, "edh_configured", lambda: False)
    assert pai_doctor._edh_section(None) is True


def _healthy_boto3_client(service, *args, **kwargs):
    """AWS reads that pass every check of `pai doctor` (synthetic placeholder account)."""
    replies = {
        "sts": {"get_caller_identity": {"Account": "111122223333",
                                        "Arn": "arn:aws:sts::111122223333:assumed-role/Engineer/jdoe"}},
        "ecr": {"describe_images": {"imageDetails": [{"imageTags": ["latest"]}]}},
        "ssm": {"get_parameter": {"Parameter": {"Name": "/physical-ai/datasets-bucket", "Value": "example"}}},
    }

    class _Client:
        def __getattr__(self, name):
            return lambda **params: replies.get(service, {}).get(name, {})

    return _Client()


@pytest.mark.parametrize("edh_doctor", ["failing", "broken"])
def test_edh_failures_are_warnings_and_keep_the_pai_doctor_result(monkeypatch, edh_doctor):
    """`pai doctor` keeps its exit semantics: the AWS prerequisites decide, EDH findings only warn."""
    from pai.commands import doctor as pai_doctor

    monkeypatch.setattr(pai_doctor.boto3, "client", _healthy_boto3_client)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setattr(doctor_mod, "edh_configured", lambda: True)
    if edh_doctor == "failing":  # not logged in: token.local fails, the token checks are skipped
        monkeypatch.setattr(doctor_mod, "build_doctor", lambda *a, **k: make_doctor(store=FakeStore(None)))
    else:
        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(doctor_mod, "build_doctor", broken)
    result = CliRunner().invoke(pai_doctor.doctor, [])
    assert result.exit_code == 0, result.output
    assert "All checks passed" in result.output
    edh_part = result.output.split("[EDH]", 1)[1]
    assert "[FAIL]" not in edh_part
    if edh_doctor == "failing":
        assert "EDH check failed: token.local" in edh_part and "pai edh doctor" in edh_part
    else:
        assert "EDH checks could not run" in edh_part

    monkeypatch.setattr(pai_doctor.boto3, "client", _fake_boto3_client)  # the AWS prerequisites still decide
    assert CliRunner().invoke(pai_doctor.doctor, []).exit_code == 1


# --------------------------------------------------------------------------------------------------- fixtures

def test_fixtures_hold_placeholders_only():
    twelve_digits = re.compile(r"(?<![0-9A-Za-z.])\d{12}(?![0-9A-Za-z.])")
    ipv4 = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
    for path in sorted(FIX.glob("*.json")):
        text = path.read_text()
        for number in twelve_digits.findall(text):
            assert number in ("111122223333", "000000000000"), (path.name, number)
        for match in ipv4.finditer(text):
            assert match.group(0).startswith("192.0.2."), (path.name, match.group(0))
        assert not re.search(r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{16,}", text), path.name
        assert "source" in json.loads(text), path.name


# --------------------------------------------------------------------------------------------------- job catalog

def test_the_job_catalog_lock_compile_and_readiness_are_checked():
    checks = run(make_doctor())
    assert checks["catalog.lock"].status == "pass" and "entries" in checks["catalog.lock"].message
    assert checks["catalog.compile"].status in ("pass", "skip")
    assert checks["catalog.readiness"].status in ("pass", "skip") and "entries" in checks["catalog.readiness"].details
    assert {"catalog.drift", "catalog.contract"} <= set(checks)


def test_a_damaged_lock_fails_and_the_readiness_is_skipped(tmp_path, monkeypatch):
    broken = tmp_path / "catalog.lock.json"
    broken.write_text("{not json")
    monkeypatch.setenv("PAI_EDH_CATALOG_LOCK", str(broken))
    checks = run(make_doctor())
    assert checks["catalog.lock"].status == "fail"
    assert checks["catalog.readiness"].status == "skip" and checks["catalog.compile"].status == "skip"


def test_a_required_entry_that_is_not_ready_fails():
    checks = run(make_doctor(catalog={"required": ["gpu-check", "no-such-entry"]}))
    assert checks["catalog.readiness"].status == "fail" and "no-such-entry" in checks["catalog.readiness"].message


# --------------------------------------------------------------------------------------------------- EKS front door

EKS_TEAM = {"clusters": {"pai-cosmos": {"namespace": "edh-jobs", "kubernetesVersion": "1.37", "ready": True,
                                        "profiles": {"gpu-check": {"image": "111122223333.dkr.ecr.us-east-2."
                                                                            "amazonaws.com/physical-ai/isaac-lab@sha256:"
                                                                            + "a" * 64, "gpus": 1, "pool": "gpu"}}}},
            "defaultCluster": "pai-cosmos"}


def test_the_eks_token_checks_run_with_the_team_settings():
    checks = run(make_doctor(eks=EKS_TEAM))
    assert {"eks.namespace", "eks.user-label", "eks.access"} <= set(checks)
    assert checks["eks.namespace"].status == "pass"


def _eks_session(cluster=None, groups=("pai-edh-submitters",), policies=()):
    cluster = cluster or {"name": "pai-cosmos", "version": "1.37",
                          "resourcesVpcConfig": {"endpointPublicAccess": False, "endpointPrivateAccess": True}}
    return FakeSession(overrides={
        ("eks", "describe_cluster"): {"cluster": cluster},
        ("eks", "describe_access_entry"): {"accessEntry": {"kubernetesGroups": list(groups)}},
        ("eks", "list_associated_access_policies"): {"associatedAccessPolicies": [{"policyArn": p} for p in policies]},
    })


def test_the_eks_aws_checks_pass_for_a_private_1_37_front_door():
    session = _eks_session()
    checks = run(make_doctor(aws=session, eks=EKS_TEAM), aws=True)
    assert checks["eks.cluster:pai-cosmos"].status == "pass"
    if "eks.access-entry:pai-cosmos" in checks and checks["eks.access-entry:pai-cosmos"].status != "skip":
        assert checks["eks.access-entry:pai-cosmos"].status == "pass"
    assert all(op.startswith(("describe_", "list_", "get_")) for service, op, _ in session.calls if service == "eks")


@pytest.mark.parametrize("cluster,text", [
    ({"name": "pai-cosmos", "version": "1.35", "resourcesVpcConfig": {"endpointPrivateAccess": True}}, "below 1.36"),
    ({"name": "pai-cosmos", "version": "1.37", "resourcesVpcConfig": {
        "endpointPublicAccess": True, "publicAccessCidrs": ["0.0.0.0/0"], "endpointPrivateAccess": True}},
     "open to every address"),
])
def test_the_eks_aws_checks_refuse_an_old_or_open_cluster(cluster, text):
    checks = run(make_doctor(aws=_eks_session(cluster=cluster), eks=EKS_TEAM), aws=True)
    assert checks["eks.cluster:pai-cosmos"].status == "fail" and text in checks["eks.cluster:pai-cosmos"].message


def test_an_access_policy_for_edhs_role_fails(monkeypatch):
    session = _eks_session(policies=("arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",))
    doctor = make_doctor(aws=session, eks=EKS_TEAM)
    original = doctor_mod.Doctor._check_eks_aws
    monkeypatch.setattr(doctor_mod.Doctor, "_check_eks_aws", lambda self, s, values: original(
        self, s, dict(values or {}, **{"configuration/ControllerIAMRoleArn": "arn:aws:iam::111122223333:role/edh-ctl"})))
    checks = run(doctor, aws=True)
    assert checks["eks.access-entry:pai-cosmos"].status == "fail"
