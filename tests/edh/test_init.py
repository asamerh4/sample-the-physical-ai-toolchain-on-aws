"""`pai edh init`: the team's non-secret EDH settings, discovered read-only and written once.

Offline: AWS is a stub built from sanitized shapes of EDH's SSM tree and the EC2 subnet answer
(``fixtures/c3/aws_discovery.json``); the portal is the conftest's TLS stand-in on 127.0.0.1, with EDH's default
self-signed certificate or a certificate from a test CA. Both directions are pinned down: a publicly trusted
portal needs nothing, every other certificate needs a CA bundle or a pin read out of band, a wrong pin or CA
sends nothing, and the presented certificate is never trusted or offered. Writes touch only the team keys of
``config.json``, atomically and with a diff; ``--dry-run`` writes nothing; no token, password, user name or AWS
profile is ever written; AWS is only read; no Region is guessed.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import stat
import subprocess
import sys
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from pai.edh import cmd_init, credentials, tls
from pai.edh import config as cfg

C3 = Path(__file__).resolve().parent / "fixtures" / "c3"
DISCOVERY = json.loads((C3 / "aws_discovery.json").read_text(encoding="utf-8"))
CLUSTER = DISCOVERY["cluster_id"]
REGION = DISCOVERY["region"]
PREFIX = f"/edh/{CLUSTER}"
PRIVATE = ["subnet-33333333333333333", "subnet-44444444444444444"]
ACM_ARN = "arn:aws:acm:eu-west-1:111122223333:certificate/00000000-0000-0000-0000-000000000000"
AWS_READS = {"get_parameters", "describe_subnets", "get_certificate"}
REPO_CONFIG = Path(cfg.__file__).resolve().parents[2] / "config.json"


# ---------------------------------------------------------------------------------------------------------
# AWS stub: read operations only; anything else is an AttributeError
# ---------------------------------------------------------------------------------------------------------

class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "synthetic"}}


class ProfileNotFound(Exception):
    pass


class FakeAws:
    def __init__(self):
        self.params = {p["Name"]: dict(p) for p in DISCOVERY["ssm_parameters"]}
        self.subnets = [dict(s) for s in DISCOVERY["describe_subnets"]["Subnets"]]
        self.region = REGION            # where EDH's parameters live
        self.default_region = REGION    # the AWS profile's own Region
        self.credentials = True
        self.errors = {}
        self.calls = []                 # (service, operation, region, kwargs)
        self.sessions = []              # (profile, region)
        self.certificate = None
        self.missing_profiles = set()

    def session(self, profile, region):
        if profile in self.missing_profiles:
            raise ProfileNotFound(profile)
        self.sessions.append((profile, region))
        return FakeSession(self, region or self.default_region)

    def set(self, key, value, kind="String"):
        name = key if key.startswith("/") else f"{PREFIX}/configuration/{key}"
        self.params[name] = {"Name": name, "Type": kind, "Value": value, "Version": 1, "DataType": "text"}

    def drop(self, key):
        self.params.pop(key if key.startswith("/") else f"{PREFIX}/configuration/{key}", None)

    def operations(self):
        return {op for _, op, _, _ in self.calls}


class FakeSession:
    def __init__(self, aws, region):
        self.aws, self.region_name = aws, region

    def get_credentials(self):
        return object() if self.aws.credentials else None

    def client(self, name, region_name=None):
        assert name in ("ssm", "ec2", "acm"), f"unexpected AWS service {name}"
        return FakeClient(self.aws, name, region_name or self.region_name)


class FakeClient:
    def __init__(self, aws, service, region):
        self.aws, self.service, self.region = aws, service, region

    def _call(self, operation, **kwargs):
        self.aws.calls.append((self.service, operation, self.region, kwargs))
        if operation in self.aws.errors:
            raise self.aws.errors[operation]

    def get_parameters(self, Names, WithDecryption=False):  # noqa: N803 - the AWS parameter names
        self._call("get_parameters", Names=list(Names), WithDecryption=WithDecryption)
        assert len(Names) <= 10, "GetParameters takes at most 10 names"
        here = self.aws.params if self.region == self.aws.region else {}
        return {"Parameters": [dict(here[n]) for n in Names if n in here],
                "InvalidParameters": [n for n in Names if n not in here]}

    def get_parameters_by_path(self, Path, Recursive=False, WithDecryption=False, MaxResults=10,  # noqa: N803
                               NextToken=None):
        self._call("get_parameters_by_path", Path=Path, Recursive=Recursive, WithDecryption=WithDecryption)
        here = self.aws.params if self.region == self.aws.region else {}
        found = [dict(v) for k, v in sorted(here.items()) if k.startswith(Path) and "/" not in k[len(Path):]]
        return {"Parameters": found}

    def describe_subnets(self, SubnetIds):  # noqa: N803
        self._call("describe_subnets", SubnetIds=list(SubnetIds))
        return {"Subnets": [dict(s) for s in self.aws.subnets if s["SubnetId"] in SubnetIds]}

    def get_certificate(self, CertificateArn):  # noqa: N803
        self._call("get_certificate", CertificateArn=CertificateArn)
        return {"Certificate": self.aws.certificate}


# ---------------------------------------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    for name in ("AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE", "AWS_CONFIG_FILE",
                 "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.delenv(name, raising=False)
    before = REPO_CONFIG.read_bytes() if REPO_CONFIG.is_file() else None
    yield
    after = REPO_CONFIG.read_bytes() if REPO_CONFIG.is_file() else None
    assert before == after, "a test changed the repository's config.json"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    path = tmp_path / "checkout" / "config.json"
    path.parent.mkdir()
    path.write_text((C3 / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(cmd_init, "_config_path", lambda: path)
    return path


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(credentials, "_aws_session", fake.session)
    monkeypatch.setattr(tls, "_aws_session", lambda region, profile: fake.session(profile, region))
    return fake


@pytest.fixture
def public_ca(monkeypatch, edh_certs):
    """A system trust store that holds the test CA, as a publicly trusted certificate's root would be."""
    real = ssl.create_default_context

    def system_store(purpose=ssl.Purpose.SERVER_AUTH, *, cafile=None, capath=None, cadata=None):
        if cafile is None and capath is None and cadata is None:
            return real(purpose, cafile=str(edh_certs.ca_cert))
        return real(purpose, cafile=cafile, capath=capath, cadata=cadata)

    monkeypatch.setattr(ssl, "create_default_context", system_store)


def alive(stub):
    stub.route("GET", "/ping", body="Alive", content_type="text/html; charset=utf-8")
    return stub


@pytest.fixture
def trusted(edh_ca_server, aws, public_ca):
    """A portal with a publicly trusted certificate that EDH records as LoadBalancerDNSName."""
    aws.set("LoadBalancerDNSName", f"127.0.0.1:{edh_ca_server.port}")
    return alive(edh_ca_server)


@pytest.fixture
def default_cert(edh_server, aws):
    """A portal that still serves EDH's default self-signed certificate."""
    aws.set("LoadBalancerDNSName", f"127.0.0.1:{edh_server.port}")
    return alive(edh_server)


def init(*args, obj=None):
    return CliRunner().invoke(cmd_init.init_cmd, [str(a) for a in args], obj=dict(obj or {}), catch_exceptions=False)


def envelope(result):
    return json.loads(result.stdout)


def edh_block(path):
    return json.loads(path.read_text(encoding="utf-8"))["edh"]


def only_ping(stub):
    assert [(r.method, r.path) for r in stub.requests] == [("GET", "/ping")]
    headers = stub.requests[0].headers
    assert not [h for h in headers if h.startswith("x-edh") or h in ("cookie", "authorization")]


# ---------------------------------------------------------------------------------------------------------
# discovery and the write
# ---------------------------------------------------------------------------------------------------------

def test_init_discovers_the_cluster_and_writes_only_the_team_keys(config_file, trusted, aws):
    before = json.loads(config_file.read_text(encoding="utf-8"))
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output

    block = edh_block(config_file)
    assert block["clusterId"] == CLUSTER and block["region"] == REGION and block["version"] == "26.11.0"
    assert block["endpoint"] == f"https://127.0.0.1:{trusted.port}"
    assert block["vpcId"] == "vpc-11111111111111111"
    assert block["desktopSubnets"] == [{"id": PRIVATE[0], "az": "eu-west-1a", "azId": "euw1-az1"},
                                       {"id": PRIVATE[1], "az": "eu-west-1b", "azId": "euw1-az2"}]
    assert block["caBundle"] == "" and block["tlsPinSha256"] == "" and "tlsCertAcmArn" not in block
    after = json.loads(config_file.read_text(encoding="utf-8"))
    for key in before:
        if key != "edh":
            assert after[key] == before[key], f"{key} changed"
    for key, value in before["edh"].items():
        if key not in cfg.TEAM_KEYS:
            assert block[key] == value, f"edh.{key} changed"
    assert set(block) - set(before["edh"]) <= set(cfg.TEAM_KEYS)
    assert block["user"] == "" and block["awsProfile"] == ""

    # AWS was only read, for EDH's own keys by name; the portal saw one anonymous GET /ping.
    assert aws.operations() <= AWS_READS
    for service, operation, region, kwargs in aws.calls:
        assert region == REGION
        if operation == "get_parameters":
            assert kwargs["WithDecryption"] is False and all(n.startswith(f"{PREFIX}/") for n in kwargs["Names"])
    asked = {n for _, op, _, kw in aws.calls if op == "get_parameters" for n in kw["Names"]}
    assert f"{PREFIX}/configuration/AWSAccountId" not in asked and f"{PREFIX}/configuration/ExampleSecureValue" not in asked
    assert [kw["SubnetIds"] for _, op, _, kw in aws.calls if op == "describe_subnets"] == [PRIVATE]
    only_ping(trusted)

    out = result.stdout
    assert f'+    "clusterId": "{CLUSTER}",' in out and '-    "clusterId": "",' in out
    assert "euw1-az1" in out and "publicly trusted (system trust store): verified" in out
    for step in ("pai edh doctor --aws", "pai edh admin bundle render", "pai edh login --user"):
        assert step in out
    assert "one-time setup" in out and "own fork only, never to a public repository" in out
    assert "111122223333" not in result.output and "ciphertext-example" not in result.output


def test_the_rewrite_changes_only_the_lines_of_the_keys_that_changed(config_file, trusted):
    original = config_file.read_text(encoding="utf-8").splitlines()
    assert init("--cluster-id", CLUSTER).exit_code == 0
    changed = config_file.read_text(encoding="utf-8").splitlines()
    kept = [line for line in original if line in changed]
    removed = [line for line in original if line not in changed]
    assert len(kept) == len(original) - len(removed)
    assert sorted(line.split(":")[0].strip() for line in removed) == ['"clusterId"', '"endpoint"', '"region"']
    assert '    "fallbackInstanceTypes": ["g6e.8xlarge"],' in changed, "the committed layout is kept"
    keys = list(json.loads("\n".join(changed))["edh"])
    assert keys[keys.index("region"):keys.index("region") + 4] == ["region", "version", "vpcId", "desktopSubnets"]
    assert keys[-1] == "batch", "new keys go next to the related team keys, not to the end"


def test_a_second_run_changes_nothing(config_file, trusted):
    assert init("--cluster-id", CLUSTER).exit_code == 0
    first = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER, "--json")
    assert result.exit_code == 0, result.output
    assert config_file.read_bytes() == first
    data = envelope(result)["data"]
    assert data["changes"] == [] and data["written"] is False


def test_dry_run_prints_the_change_and_writes_nothing(config_file, trusted):
    before = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER, "--dry-run")
    assert result.exit_code == 0, result.output
    assert config_file.read_bytes() == before
    assert "Dry run: nothing was written" in result.stdout and f'"clusterId": "{CLUSTER}"' in result.stdout
    assert "+    \"region\": \"eu-west-1\"," in result.stdout


def test_json_output_is_one_envelope(config_file, trusted):
    result = init("--cluster-id", CLUSTER, "--json")
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "init" and doc["ok"] is True
    data = doc["data"]
    assert data["discovered"] is True and data["region_source"] == "EDH" and data["tls_mode"] == "system"
    assert data["tls"]["edh_answered"] is True and data["written"] is True
    assert {c["key"] for c in data["changes"]} >= {"edh.clusterId", "edh.endpoint", "edh.region", "edh.version",
                                                   "edh.vpcId", "edh.desktopSubnets"}
    assert data["desktop_subnets"][1] == {"id": PRIVATE[1], "az": "eu-west-1b", "az_id": "euw1-az2"}
    assert data["discovery"]["dcv_instances"]["denied"] == ["*.48xlarge"]
    assert data["discovery"]["roles"]["vdi_node"] == "edh-example-VdiNodeRole-EXAMPLE"
    assert set(data["discovery"]["roles"]) == {"controller", "vdi_node"}, "no HPC compute-node role: PAI uses none"
    assert data["next_steps"][0] == "pai edh doctor --aws"
    assert result.stderr == "", "JSON mode keeps notes out of the terminal"


def test_the_group_supplies_the_cluster_id_and_json_mode(config_file, trusted):
    from pai.commands import edh as edh_cmd

    edh_cmd.register(click.Group(name="pai"))
    assert "init" in edh_cmd.edh_group.commands
    result = CliRunner().invoke(edh_cmd.edh_group, ["--cluster-id", CLUSTER, "--json", "init"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert envelope(result)["data"]["cluster_id"] == CLUSTER
    help_text = CliRunner().invoke(edh_cmd.edh_group, ["init", "--help"]).stdout
    for option in ("--cluster-id", "--endpoint", "--ca-bundle", "--tls-pin-from-acm", "--tls-pin-sha256",
                   "--dry-run", "--no-discover", "--region"):
        assert option in help_text


def test_what_init_writes_is_what_the_commands_read(config_file, trusted):
    assert init("--cluster-id", CLUSTER, "--project", "team-a", "--availability", "workday-hold").exit_code == 0
    settings = cfg.load_settings(config=json.loads(config_file.read_text()), environ={}, remembered=False)
    assert settings.cluster_id == CLUSTER and settings.region == REGION and settings.edh_version == "26.11.0"
    assert settings.endpoint == f"https://127.0.0.1:{trusted.port}" and settings.project == "team-a"
    assert settings.availability_default == "workday" and settings.vpc_id == "vpc-11111111111111111"
    assert settings.desktop_subnets[0] == {"id": PRIVATE[0], "az": "eu-west-1a", "az_id": "euw1-az1"}
    assert cfg.subnet_for_zone(settings, "euw1-az2") == PRIVATE[1]
    assert cfg.subnet_for_zone(settings, "EU-WEST-1A") == PRIVATE[0]
    assert cfg.subnet_for_zone(settings, "euw1-az3") is None and cfg.subnet_for_zone(settings, None) is None


def test_a_snake_case_key_and_a_cluster_override_are_updated_in_place(config_file, trusted):
    full = json.loads(config_file.read_text())
    full["edh"].pop("clusterId")
    full["edh"]["cluster_id"] = "edh-old"
    full["edh"]["clusters"] = {CLUSTER: {"endpoint": "https://old.example.com"}}
    config_file.write_text(cfg.render_config(full))
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["cluster_id"] == CLUSTER and "clusterId" not in block
    assert block["clusters"][CLUSTER]["endpoint"] == f"https://127.0.0.1:{trusted.port}"
    assert "the configured cluster edh-old is replaced" in result.stderr
    assert cfg.load_settings(CLUSTER, config=json.loads(config_file.read_text()), environ={},
                             remembered=False).endpoint == f"https://127.0.0.1:{trusted.port}"


def test_personal_values_stay_out_and_are_never_written(config_file, trusted, monkeypatch):
    full = json.loads(config_file.read_text())
    full["edh"]["user"] = "jdoe"
    config_file.write_text(cfg.render_config(full))
    monkeypatch.setenv("PAI_EDH_TOKEN", "edh_" + "Z" * 48)
    monkeypatch.setenv("PAI_EDH_ENDPOINT", "https://edh.example.com")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    text = config_file.read_text()
    assert "edh_" + "Z" * 48 not in text and edh_block(config_file)["user"] == "jdoe"
    assert "user names do not belong in the team's settings" in result.stderr
    assert "PAI_EDH_ENDPOINT is set in your environment" in result.stderr
    state = Path(os.environ["PAI_EDH_STATE_DIR"])
    assert not state.exists() or not any(state.iterdir()), "init writes nothing but config.json"


def test_a_broken_team_key_is_replaced_not_a_dead_end(config_file, trusted, monkeypatch):
    full = json.loads(config_file.read_text())
    full["edh"]["desktopSubnets"] = "not-a-subnet"
    config_file.write_text(cfg.render_config(full))
    with pytest.raises(cfg.EdhConfigError):
        cfg.load_settings(config=full, environ={}, remembered=False)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    assert "the current EDH settings are invalid" in result.stderr
    assert [s["id"] for s in edh_block(config_file)["desktopSubnets"]] == PRIVATE
    monkeypatch.setenv("PAI_EDH_ENDPOINT", "http://edh.example.com")  # not fixable in config.json: stop
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "PAI_EDH_* variable" in result.stderr


def test_the_team_keys_refuse_secrets_and_personal_values():
    full = json.loads((C3 / "config.json").read_text())
    for updates in ({"user": "jdoe"}, {"awsProfile": "team"}, {"token": "x"}, {"password": "x"},
                    {"tokenSecretId": "physical-ai/edh/x"}):
        with pytest.raises(cfg.EdhConfigError, match="not a team setting"):
            cfg.updated_config(full, updates)
    with pytest.raises(cfg.EdhConfigError, match="looks like a token or a password"):
        cfg.updated_config(full, {"endpoint": "edh_" + "A" * 48})
    with pytest.raises(cfg.EdhConfigError, match="looks like a token or a password"):
        cfg.updated_config(full, {"project": "password=hunter2hunter2"})
    new, changes = cfg.updated_config(full, {"clusterId": CLUSTER, "vpcId": ""})
    assert changes == [("edh.clusterId", "", CLUSTER)] and "vpcId" not in new["edh"], "unset keys are not added"
    assert full["edh"]["clusterId"] == "", "the input stays unchanged"


# ---------------------------------------------------------------------------------------------------------
# certificate trust: never on first use, never off
# ---------------------------------------------------------------------------------------------------------

def test_edh_default_certificate_needs_an_option_and_is_never_trusted_on_first_use(config_file, default_cert,
                                                                                    edh_certs):
    before = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2
    assert "not publicly trusted" in result.stderr and "--tls-pin-from-acm" in result.stderr
    assert "cannot be turned off" in result.stderr
    assert edh_certs.default_pin not in result.output, "the presented certificate is never offered"
    assert default_cert.requests == [] and config_file.read_bytes() == before

    doc = envelope(init("--cluster-id", CLUSTER, "--json"))
    assert doc["ok"] is False and doc["error"]["exit"] == 2 and edh_certs.default_pin not in json.dumps(doc)


def test_a_pin_read_out_of_band_verifies_the_default_certificate(config_file, default_cert, edh_certs):
    result = init("--cluster-id", CLUSTER, "--tls-pin-sha256", edh_certs.default_pin.upper())
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["tlsPinSha256"] == edh_certs.default_pin and block["caBundle"] == ""
    assert "certificate pin (--tls-pin-sha256): verified" in result.stdout
    assert "A certificate pin breaks" in result.stderr
    only_ping(default_cert)


def test_a_wrong_pin_sends_nothing_and_writes_nothing(config_file, default_cert, edh_certs):
    before = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER, "--tls-pin-sha256", edh_certs.server_pin)
    assert result.exit_code == 7 and "does not match the pin" in result.stderr
    assert edh_certs.default_pin not in result.output
    assert default_cert.requests == [] and config_file.read_bytes() == before


def test_the_pin_can_come_from_acm(config_file, default_cert, edh_certs, aws):
    aws.certificate = edh_certs.default_cert.read_text()
    result = init("--cluster-id", CLUSTER, "--tls-pin-from-acm", ACM_ARN)
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["tlsPinSha256"] == edh_certs.default_pin and block["tlsCertAcmArn"] == ACM_ARN
    keys = list(block)
    assert keys.index("tlsCertAcmArn") == keys.index("tlsPinSha256") + 1
    assert [(s, op, r) for s, op, r, _ in aws.calls if s == "acm"] == [("acm", "get_certificate", "eu-west-1")]
    assert aws.operations() <= AWS_READS
    result = init("--cluster-id", CLUSTER, "--tls-pin-from-acm", "arn:aws:acm:eu-west-1:111122223333:nope")
    assert result.exit_code == 2 and "expected an ACM certificate ARN" in result.stderr
    aws.errors["get_certificate"] = ClientError("AccessDeniedException")
    result = init("--cluster-id", CLUSTER, "--tls-pin-from-acm", ACM_ARN)
    assert result.exit_code == 3 and "acm:GetCertificate" in result.stderr


def test_a_private_ca_needs_its_bundle(config_file, edh_ca_server, aws, edh_certs):
    aws.set("LoadBalancerDNSName", f"127.0.0.1:{edh_ca_server.port}")
    alive(edh_ca_server)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "not publicly trusted" in result.stderr
    result = init("--cluster-id", CLUSTER, "--ca-bundle", edh_certs.other_ca_cert)
    assert result.exit_code == 7 and "does not verify against the CA bundle" in result.stderr
    assert edh_ca_server.requests == []
    result = init("--cluster-id", CLUSTER, "--ca-bundle", edh_certs.ca_cert)
    assert result.exit_code == 0, result.output
    # Outside the checkout and the home directory: the absolute path is kept, with a warning for the team.
    assert edh_block(config_file)["caBundle"] == os.path.abspath(edh_certs.ca_cert)
    assert os.path.isabs(edh_block(config_file)["caBundle"])
    assert "every computer of the team needs the CA file at exactly that path" in result.stderr


def test_a_ca_bundle_in_the_checkout_or_the_home_directory_is_stored_portably(config_file, edh_ca_server, aws,
                                                                              edh_certs, tmp_path):
    aws.set("LoadBalancerDNSName", f"127.0.0.1:{edh_ca_server.port}")
    alive(edh_ca_server)
    inside = config_file.parent / "certs" / "edh-ca.pem"
    inside.parent.mkdir()
    inside.write_bytes(edh_certs.ca_cert.read_bytes())
    result = init("--cluster-id", CLUSTER, "--ca-bundle", inside)
    assert result.exit_code == 0, result.output
    assert edh_block(config_file)["caBundle"] == "certs/edh-ca.pem", "relative to the folder of config.json"
    assert "exactly that path" not in result.stderr
    # Every computer resolves it from its own checkout.
    settings = cfg.load_settings(config=json.loads(config_file.read_text()), environ={}, remembered=False,
                                 config_dir=config_file.parent)
    assert settings.ca_bundle == str(inside)

    home = Path(os.environ["HOME"])
    in_home = home / "certs" / "team-ca.pem"
    in_home.parent.mkdir(parents=True)
    in_home.write_bytes(edh_certs.ca_cert.read_bytes())
    result = init("--cluster-id", CLUSTER, "--ca-bundle", in_home)
    assert result.exit_code == 0, result.output
    assert edh_block(config_file)["caBundle"] == "~/certs/team-ca.pem"
    result = init("--cluster-id", CLUSTER, "--ca-bundle", "~/certs/team-ca.pem")
    assert result.exit_code == 0 and edh_block(config_file)["caBundle"] == "~/certs/team-ca.pem"


def test_a_trusted_certificate_clears_an_old_pin(config_file, trusted):
    full = json.loads(config_file.read_text())
    full["edh"].update(clusterId=CLUSTER, tlsPinSha256="a" * 64, tlsCertAcmArn=ACM_ARN)
    config_file.write_text(cfg.render_config(full))
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["tlsPinSha256"] == "" and block["tlsCertAcmArn"] == ""


def test_certificate_options_are_checked_before_anything_is_read(config_file, aws, edh_certs, tmp_path):
    for args, text in (
            (["--tls-pin-sha256", "abc"], "64 hex characters"),
            (["--ca-bundle", tmp_path / "missing.pem"], "is not a readable file"),
            (["--ca-bundle", edh_certs.ca_cert, "--tls-pin-sha256", edh_certs.default_pin], "choose one"),
            (["--endpoint", "http://edh.example.com"], "must start with https://"),
            (["--no-discover"], "--no-discover needs --endpoint"),
            (["--region", "west"], "is not an AWS Region name")):
        result = init("--cluster-id", CLUSTER, *args)
        assert result.exit_code == 2 and text in result.stderr, (args, result.output)
    assert aws.calls == [] and aws.sessions == []
    assert init("--cluster-id", "cluster-1").exit_code == 2
    result = init()
    assert result.exit_code == 2 and "no EDH cluster id" in result.stderr


def test_tls_verification_cannot_be_turned_off(config_file, default_cert, monkeypatch):
    for name, value in {"PAI_EDH_INSECURE": "1", "PAI_EDH_INSECURE_TLS_FOR_TESTS": "1", "PYTHONHTTPSVERIFY": "0",
                        "SSL_CERT_FILE": "", "REQUESTS_CA_BUNDLE": ""}.items():
        monkeypatch.setenv(name, value)
    assert init("--cluster-id", CLUSTER).exit_code == 2 and default_cert.requests == []
    names = {p.name for p in cmd_init.init_cmd.params}
    assert not [n for n in names if re.search(r"insecure|verify|skip|unsafe|trust", n)]


# ---------------------------------------------------------------------------------------------------------
# without AWS, and the endpoint EDH records
# ---------------------------------------------------------------------------------------------------------

def test_without_aws_credentials_init_takes_the_endpoint(config_file, edh_server, edh_certs, aws):
    aws.credentials = False
    alive(edh_server)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "nothing can be discovered: no AWS credentials" in result.stderr
    result = init("--cluster-id", CLUSTER, "--endpoint", edh_server.url, "--tls-pin-sha256", edh_certs.default_pin)
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["endpoint"] == edh_server.url and block["clusterId"] == CLUSTER
    assert block["region"] == "" and "version" not in block, "no Region is guessed and nothing is discovered"
    assert "no AWS credentials: nothing is discovered" in result.stderr
    assert "pai edh doctor " in result.stdout and "pai edh doctor --aws" not in result.stdout
    assert aws.operations() == set()


def test_without_the_aws_sdk_init_takes_the_endpoint(config_file, edh_server, edh_certs):
    alive(edh_server)  # the hermetic conftest has no AWS SDK session
    result = init("--cluster-id", CLUSTER, "--endpoint", edh_server.url, "--tls-pin-sha256", edh_certs.default_pin,
                  "--region", "eu-central-1")
    assert result.exit_code == 0, result.output
    assert "boto3" in result.stderr and edh_block(config_file)["region"] == "eu-central-1"


def test_no_discover_makes_no_aws_call(config_file, edh_server, edh_certs, aws):
    alive(edh_server)
    result = init("--cluster-id", CLUSTER, "--endpoint", edh_server.url, "--tls-pin-sha256", edh_certs.default_pin,
                  "--no-discover")
    assert result.exit_code == 0, result.output
    assert aws.calls == [] and aws.sessions == []


def test_the_endpoint_must_be_one_that_edh_records(config_file, default_cert, edh_certs, aws):
    before = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER, "--endpoint", "https://edh.example.com", "--tls-pin-sha256",
                  edh_certs.default_pin)
    assert result.exit_code == 2 and "EDH records the portal of this cluster as" in result.stderr
    assert "pai edh login` refuses" in result.stderr
    assert default_cert.requests == [] and config_file.read_bytes() == before
    result = init("--cluster-id", CLUSTER, "--endpoint", default_cert.url, "--tls-pin-sha256", edh_certs.default_pin,
                  "--json")
    assert result.exit_code == 0, result.output
    assert envelope(result)["data"]["endpoint_source"] == "--endpoint, recorded by EDH"


def test_the_controller_url_is_the_portal_only_without_a_load_balancer_name(config_file, edh_server, edh_certs, aws):
    aws.drop("LoadBalancerDNSName")
    aws.set("ControllerWebUIUrl", f"https://127.0.0.1:{edh_server.port}")
    alive(edh_server)
    result = init("--cluster-id", CLUSTER, "--tls-pin-sha256", edh_certs.default_pin)
    assert result.exit_code == 0, result.output
    assert edh_block(config_file)["endpoint"] == edh_server.url
    assert "controller's own listener" in result.stderr
    aws.drop("ControllerWebUIUrl")
    result = init("--cluster-id", CLUSTER, "--tls-pin-sha256", edh_certs.default_pin)
    assert result.exit_code == 2 and "records no portal address" in result.stderr


# ---------------------------------------------------------------------------------------------------------
# Region: from EDH or configured, never guessed
# ---------------------------------------------------------------------------------------------------------

def _without_region(path):
    full = json.loads(path.read_text())
    full.pop("aws")
    path.write_text(cfg.render_config(full))


def test_no_region_is_guessed(config_file, trusted, aws, monkeypatch):
    _without_region(config_file)
    aws.default_region = None
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "the CLI does not guess one" in result.stderr
    assert not [c for c in aws.calls if c[0] == "ssm"]
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    result = init("--cluster-id", CLUSTER, "--json")
    assert result.exit_code == 0, result.output
    assert envelope(result)["data"]["region"] == REGION
    assert {region for _, _, region, _ in aws.calls} == {REGION}


def test_the_profiles_region_is_used_and_named(config_file, trusted, aws):
    _without_region(config_file)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    assert f"in {REGION}, read-only (Region from the AWS profile)" in result.stderr


def test_a_cluster_that_is_not_in_the_region_is_reported_with_the_regions_source(config_file, trusted, aws):
    result = init("--cluster-id", CLUSTER, "--region", "eu-central-1")
    assert result.exit_code == 4
    assert f"no EDH cluster {CLUSTER} in eu-central-1 (from --region)" in result.stderr
    assert "--region" in result.stderr and trusted.requests == []


def test_edh_names_its_own_region_and_cluster(config_file, trusted, aws):
    aws.set("Region", "eu-central-1")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "runs in eu-central-1" in result.stderr
    aws.set("Region", REGION)
    aws.set("ClusterId", "edh-other")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "names edh-other" in result.stderr


# ---------------------------------------------------------------------------------------------------------
# discovery details and failures
# ---------------------------------------------------------------------------------------------------------

def test_discovery_needs_read_access_or_falls_back_to_the_endpoint(config_file, default_cert, edh_certs, aws):
    aws.errors["get_parameters"] = ClientError("AccessDeniedException")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 3 and f"ssm:GetParameters on parameter{PREFIX}/*" in result.stderr
    result = init("--cluster-id", CLUSTER, "--endpoint", default_cert.url, "--tls-pin-sha256", edh_certs.default_pin)
    assert result.exit_code == 0, result.output
    assert "nothing is discovered; the portal comes from --endpoint" in result.stderr
    assert "version" not in edh_block(config_file)


def test_an_empty_record_means_no_cluster(config_file, trusted, aws):
    aws.params = {}
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 4 and "no EDH cluster" in result.stderr and trusted.requests == []


def test_missing_zone_details_only_warn(config_file, trusted, aws):
    aws.errors["describe_subnets"] = ClientError("UnauthorizedOperation")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    assert "cannot read the Availability Zones" in result.stderr
    assert edh_block(config_file)["desktopSubnets"] == [{"id": PRIVATE[0]}, {"id": PRIVATE[1]}]


def test_secure_strings_and_malformed_values_are_not_recorded(config_file, trusted, aws):
    aws.set("VpcId", "ciphertext-example", kind="SecureString")
    aws.set("PrivateSubnets", "['subnet-33333333333333333', 'not-a-subnet']")
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert "vpcId" not in block and [s["id"] for s in block["desktopSubnets"]] == [PRIVATE[0]]
    assert "ciphertext-example" not in result.output and "unexpected private subnet" in result.stderr


def test_readiness_release_and_desktop_types_are_checked(config_file, trusted, aws):
    full = json.loads(config_file.read_text())
    full["edh"]["fallbackInstanceTypes"] = ["g7.4xlarge", "g6e.48xlarge", "r7i.large"]
    full["edh"]["reserved"] = {"subnetId": "subnet-55555555555555555"}
    config_file.write_text(cfg.render_config(full))
    aws.set(f"{PREFIX}/cdk_completed", "false")
    aws.set("Version", "27.1.0")
    result = init("--cluster-id", CLUSTER, "--json")
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    rows = {r["instance_type"]: r["status"] for r in doc["data"]["desktop_types"]}
    assert rows == {"g6e.4xlarge": "allowed", "g7.4xlarge": "allowed", "g6e.48xlarge": "denied",
                    "r7i.large": "not-listed"}
    warnings = "\n".join(doc["warnings"])
    for text in ("has not finished installing", "27.1.0 is not a tested release", "DCV deny list (*.48xlarge)",
                 "r7i.large is not in the cluster's DCV allow list", "subnet-55555555555555555 is not one of EDH's"):
        assert text in warnings


def test_a_missing_profile_is_a_usage_error(config_file, trusted, aws):
    aws.missing_profiles.add("nobody")
    result = init("--cluster-id", CLUSTER, "--profile", "nobody")
    assert result.exit_code == 2 and "does not exist" in result.stderr
    assert "nobody" not in config_file.read_text(), "the profile is never written"


def test_the_portal_must_answer_like_edh(config_file, edh_ca_server, aws, public_ca):
    aws.set("LoadBalancerDNSName", f"127.0.0.1:{edh_ca_server.port}")  # no /ping route: plain 404
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 0, result.output
    assert "not like an EDH portal" in result.stderr and "did not answer like EDH" in result.stdout


def test_an_unreachable_portal_writes_nothing(config_file, aws, edh_certs):
    aws.set("LoadBalancerDNSName", "127.0.0.1:9")  # the discard port: nothing listens
    before = config_file.read_bytes()
    result = init("--cluster-id", CLUSTER, "--tls-pin-sha256", edh_certs.default_pin, "--timeout", "2")
    assert result.exit_code == 7 and "cannot reach the portal" in result.stderr
    assert config_file.read_bytes() == before


def test_a_cluster_change_without_discovery_clears_what_belonged_to_the_old_cluster(config_file, edh_server,
                                                                                    edh_certs):
    full = json.loads(config_file.read_text())
    full["edh"].update(clusterId=CLUSTER, region=REGION, version="26.11.0", vpcId="vpc-11111111111111111",
                       desktopSubnets=[{"id": PRIVATE[0]}])
    config_file.write_text(cfg.render_config(full))
    alive(edh_server)
    result = init("--cluster-id", "edh-other", "--endpoint", edh_server.url, "--tls-pin-sha256",
                  edh_certs.default_pin, "--no-discover")
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["clusterId"] == "edh-other" and block["version"] == "" and block["vpcId"] == ""
    assert block["desktopSubnets"] == [] and block["region"] == REGION
    assert f"edh.region stays {REGION}" in result.stderr


# ---------------------------------------------------------------------------------------------------------
# the file: atomic, layout-preserving, outside a checkout
# ---------------------------------------------------------------------------------------------------------

def test_the_committed_layouts_round_trip_unchanged():
    for path in (REPO_CONFIG, C3 / "config.json"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert cfg.render_config(json.loads(text)) == text, f"{path.name} would be reformatted"


def test_write_config_is_atomic_and_refuses_a_concurrent_change(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(cfg.render_config({"edh": {"clusterId": ""}}))
    os.chmod(path, 0o640)
    text = path.read_text()
    with pytest.raises(cfg.ConfigChangedError):
        cfg.write_config(path, {"edh": {"clusterId": CLUSTER}}, expected_text=text + " ")
    assert path.read_text() == text

    def failing_replace(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cfg.os, "replace", failing_replace)
    with pytest.raises(OSError):
        cfg.write_config(path, {"edh": {"clusterId": CLUSTER}}, expected_text=text)
    assert path.read_text() == text and sorted(p.name for p in tmp_path.iterdir()) == ["config.json"]
    monkeypatch.undo()

    link = tmp_path / "link.json"
    link.symlink_to(path)
    cfg.write_config(link, {"edh": {"clusterId": CLUSTER}}, expected_text=text)
    assert link.is_symlink() and json.loads(path.read_text())["edh"]["clusterId"] == CLUSTER
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_changed_file_is_not_overwritten(config_file, trusted, monkeypatch):
    real = cfg.write_config

    def edited_meanwhile(path, data, *, expected_text=None):
        Path(path).write_text(Path(path).read_text() + "\n")
        return real(path, data, expected_text=expected_text)

    monkeypatch.setattr(cfg, "write_config", edited_meanwhile)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 8 and "changed while it was being updated" in result.stderr
    assert edh_block(config_file)["clusterId"] == ""


def test_outside_a_checkout_only_a_dry_run_works(trusted, monkeypatch):
    monkeypatch.setattr(cmd_init, "_config_path", lambda: None)
    result = init("--cluster-id", CLUSTER)
    assert result.exit_code == 2 and "no config.json found" in result.stderr
    result = init("--cluster-id", CLUSTER, "--dry-run", "--region", REGION)
    assert result.exit_code == 0, result.output
    assert f'"clusterId": "{CLUSTER}"' in result.stdout and "nothing was written" in result.stdout


# ---------------------------------------------------------------------------------------------------------
# helpers and module hygiene
# ---------------------------------------------------------------------------------------------------------

def test_recorded_values_are_parsed_like_edh_stores_them():
    assert cmd_init.parse_list("['g6e.*', 'g7.*']") == ["g6e.*", "g7.*"]
    assert cmd_init.parse_list('["a", "b"]') == ["a", "b"] and cmd_init.parse_list("a, b") == ["a", "b"]
    assert cmd_init.parse_list("") == [] and cmd_init.parse_list(None) == [] and cmd_init.parse_list("[]") == []
    assert cmd_init.endpoint_from_record("portal.edh.example.com") == "https://portal.edh.example.com"
    assert cmd_init.endpoint_from_record("Portal.Edh.Example.com.") == "https://portal.edh.example.com"
    assert cmd_init.endpoint_from_record("https://192.0.2.10:8443") == "https://192.0.2.10:8443"
    assert cmd_init.endpoint_from_record("http://portal.edh.example.com") is None
    assert cmd_init.endpoint_from_record("https://[::1") is None and cmd_init.endpoint_from_record(None) is None
    rows = cmd_init.check_desktop_types(["g6e.4xlarge", "G6E.48XLARGE", "m7i.large"], ["g6e.*"], ["*.48xlarge"])
    assert [r["status"] for r in rows] == ["allowed", "denied", "not-listed"]
    assert cmd_init.check_desktop_types(["g6e.4xlarge"], [], [])[0]["status"] == "unknown"


def test_no_region_is_hard_coded_in_init_or_the_settings():
    literal = re.compile(r"[\"'](?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:gov-)?[a-z]+-\d+[\"']")
    for module in (cmd_init, cfg):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not literal.findall(source), f"{module.__name__} names a Region"
    assert cfg.DEFAULT_REGION is None


def test_importing_init_does_not_load_boto3():
    probe = "import sys, pai.edh.cmd_init; print('boto3' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"


# ---------------------------------------------------------------------------------------------------------
# --refresh: the PAI deployment's team blocks
# ---------------------------------------------------------------------------------------------------------

def _deployment(aws, project="physical-ai"):
    aws.set(f"/{project}/edh/job-catalog", json.dumps({
        "schema": "pai.edh/job-catalog-deployment-v1", "catalog_digest": "sha256:" + "0" * 64,
        "buckets": {"outputs": "example-checkpoints", "datasets": "example-datasets", "models": "example-models",
                    "records": "example-run-records"},
        "records_uri": "s3://example-run-records/v1",
        "batch": {"name_prefix": "pai-dev-", "log_group": "/aws/batch/pai-dev-edh", "queues": {"isaac-lab": "pai-dev-isaac-lab"}},
        "entries": {"gpu-check": {"state": "ok", "batch": "deployed"}, "isaac-lab-ppo": {"state": "ok", "batch": "deployed"},
                    "gr00t-n17-finetune": {"state": "needs-image", "batch": "needs-image"},
                    "cosmos3-nano-generate": {"state": "ok", "batch": "none"}}}))
    front_door = {"schema": "pai-edh-eks/1", "cluster": "pai-cosmos", "kubernetes_version": "1.37",
                  "engine": "native", "namespace": "edh-jobs", "edh_cluster_ids": [CLUSTER], "ready": True,
                  "job_role_arn": "arn:aws:iam::111122223333:role/pai-dev-edh-eks-pai-cosmos-job",
                  "pools": {"gpu": {"instance_types": ["g6e.4xlarge"], "gpus_per_node": 1, "max_nodes": 2}},
                  "limits": {"max_cpu": 16, "max_memory_gib": 128, "max_job_seconds": 86400, "job_ttl_seconds": 3600},
                  "quota": {"gpus": 4}, "outputs": {"bucket": "example-checkpoints", "prefix": "edh-runs/"},
                  "profiles": {"cosmos3-nano-generate": {
                      "image": "111122223333.dkr.ecr.eu-west-1.amazonaws.com/physical-ai/cosmos3@sha256:" + "a" * 64,
                      "gpus": 1, "cpu": 8, "memory_gib": 64, "pool": "gpu", "max_runtime_s": 7200,
                      "allowed_env": ["PROMPT"], "allow_command": False, "write_prefix": "edh-runs/cosmos3-nano-generate/"}},
                  "log_group": None}
    aws.set(f"/{project}/edh/eks/pai-cosmos", json.dumps(front_door))
    other = dict(front_door, cluster="pai-other", edh_cluster_ids=["edh-other"])
    aws.set(f"/{project}/edh/eks/pai-other", json.dumps(other))


def test_refresh_writes_the_pai_deployment_team_blocks(config_file, trusted, aws):
    _deployment(aws)
    result = init("--cluster-id", CLUSTER, "--refresh", "--json")
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["batch"] == {"namePrefix": "pai-dev-", "logGroup": "/aws/batch/pai-dev-edh",
                              "defaultQueue": "pai-dev-isaac-lab"}
    assert block["runs"] == {"recordsBucket": "example-run-records", "outputsBucket": "example-checkpoints",
                             "modelsBucket": "example-models"}
    assert block["catalog"] == {"skipped": {"gr00t-n17-finetune": {"batch": "needs-image"}}}
    eks = block["eks"]
    assert list(eks["clusters"]) == ["pai-cosmos"] and eks["defaultCluster"] == "pai-cosmos", "only this cluster's"
    assert "job_role_arn" not in json.dumps(eks) and "jobRoleArn" not in json.dumps(eks), "no role ARN"
    assert eks["clusters"]["pai-cosmos"]["profiles"]["cosmos3-nano-generate"]["allowedEnv"] == ["PROMPT"]
    data = envelope(result)["data"]["pai_deployment"]
    assert data["job_catalog"]["deployed"] == ["gpu-check", "isaac-lab-ppo"] and data["eks_clusters"] == ["pai-cosmos"]
    assert aws.operations() <= AWS_READS | {"get_parameters_by_path"}
    by_path = [kw for _, op, _, kw in aws.calls if op == "get_parameters_by_path"]
    assert by_path == [{"Path": "/physical-ai/edh/eks/", "Recursive": False, "WithDecryption": False}]
    # The settings load and the CLI reads them.
    settings = cfg.load_settings(config=json.loads(config_file.read_text()), environ={})
    assert settings.runs["records_bucket"] == "example-run-records" and settings.eks["default_cluster"] == "pai-cosmos"


def test_refresh_keeps_what_the_team_set_and_needs_aws(config_file, trusted, aws):
    full = json.loads(config_file.read_text())
    full["edh"]["runs"] = {"localDir": "~/my-runs", "outputsExpireDays": 30}
    full["edh"]["catalog"] = {"lock": "team/catalog.lock.json", "required": ["gpu-check"]}
    config_file.write_text(cfg.render_config(full))
    _deployment(aws, project="team-ai")
    result = init("--cluster-id", CLUSTER, "--refresh", "--pai-project", "team-ai")
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block["runs"]["localDir"] == "~/my-runs" and block["runs"]["outputsExpireDays"] == 30
    assert block["catalog"]["lock"] == "team/catalog.lock.json" and block["catalog"]["required"] == ["gpu-check"]
    assert block["catalog"]["project"] == "team-ai"
    assert init("--cluster-id", CLUSTER, "--refresh", "--no-discover", "--endpoint", "https://edh.example.com").exit_code == 2
    assert init("--cluster-id", CLUSTER, "--refresh", "--pai-project", "Bad_Name").exit_code == 2


def test_refresh_without_a_deployment_changes_no_team_block(config_file, trusted, aws):
    result = init("--cluster-id", CLUSTER, "--refresh", "--json")
    assert result.exit_code == 0, result.output
    block = edh_block(config_file)
    assert block.get("batch") == {} and not block.get("eks") and "runs" not in block
    assert any("not deployed" in w for w in envelope(result)["warnings"])

