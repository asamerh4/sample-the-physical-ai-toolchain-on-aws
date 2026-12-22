"""Public-repository hygiene for the EDH integration: edh-on-aws/, pai/edh/, the `pai edh` group, tests/edh/ and
the edh block of config.json.

The repository's own publication rules (isaac-lab-arena-on-aws/tests/test_oss_hygiene.py) scan the Arena
component only. This test applies the same rules to the EDH files, plus rules for what an EDH integration could
leak from the environment it was built and tested in:

* no identifiers of internal design or decision registers (decision, feature-request, risk, prerequisite,
  assumption or gate-item numbers); the operator bundle's own step ids (``OP-*``) are product features;
* no real-looking AWS resource ids (capacity reservations, subnets, VPCs, security groups, instances, AMIs and
  more) and no account ids other than the documented placeholders;
* no public IPv4 addresses (private ranges and the documentation ranges 192.0.2.0/24, 198.51.100.0/24 and
  203.0.113.0/24 are fine);
* no value of the environment this checkout is used with: the EDH cluster ids, portal hosts and user names that
  `pai edh login` remembered on this computer, and the computer's AWS profile names. They are read when the
  test runs, so this file names none of them; on a computer without them that part checks nothing;
* the committed edh block of config.json holds no identifying value.
"""

from __future__ import annotations

import configparser
import importlib.util
import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCANNED = ("edh-on-aws", "pai/edh", "pai/commands/edh.py", "tests/edh", "tests/test_edh_ownership_boundary.py",
           # Files the EDH integration adds to other components (whole component folders hold upstream values).
           "isaac-lab-on-aws/infra/scheduling_ssm.tf", "isaac-lab-on-aws/infra/tests/scheduling_ssm.tftest.hcl",
           "isaac-gr00t-on-aws/infra/scheduling_ssm.tf", "isaac-gr00t-on-aws/infra/tests/scheduling_ssm.tftest.hcl",
           "cosmos-on-aws/infra/eks_edh.tf", "cosmos-on-aws/infra/tests/eks_edh.tftest.hcl")
BINARY = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".pyc", ".whl", ".lock.hcl")

REGISTER_ID = re.compile(r"(?<![\w-])(?:D|U|FR|NF|RK|PQ|OQ|RS|A|J)-\d{1,2}(?![\w-])|(?<![\w-])V-[A-Z]{1,2}\d{1,2}\b"
                         r"|\bPoC-\d\b|\bdecision [A-Z]{1,2}-\d")
# Current AWS ids carry 17 hex characters and start with 0; the fixtures use other first digits on purpose.
RESOURCE_ID = re.compile(r"\b(?:cr|subnet|vpc|sg|i|eni|igw|nat|rtb|vol|snap|ami|lt|acl|pl|tgw|vpce)-"
                         r"(0[0-9a-f]{16})\b")
ACCOUNT_ID = re.compile(r"(?<![\w.])\d{12}(?![\w.])")
PLACEHOLDER_ACCOUNTS = {"111122223333", "123456789012", "000000000000"}  # the documented placeholders
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\d)")
# Version context: the word version, Isaac and release lines, and pinned versions (name==1.2.3.4).
VERSION_CONTEXT = re.compile(r"(?i)version|isaac|release|==")
# The job catalog's PAI_CATALOG marker v1/<version>/<first 12 hex of the digest> can be all digits.
CATALOG_MARKER = re.compile(r"v1/\d+/[0-9a-f]{12}\b")
EXAMPLE_CLUSTERS = {"edh-example", "edh-team1", "edh-test", "edh-test1", "edh-test2", "edh-other"}
EXAMPLE_USERS = {"jdoe", "alice", "bob", "carol", "dave", "erin", "frank", "gina", "hank", "asmith", "ops", "admin",
                 "mallory", "ghost", "zoe", "ann", "test", "user", "nobody"}


def _files() -> list:
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                             "--", *SCANNED], capture_output=True, text=True, check=True).stdout.split("\0")
    paths = sorted(REPO / p for p in set(listed) - {""} if "__pycache__" not in p and not p.endswith(BINARY))
    assert paths, "the hygiene scan found no EDH files"
    return [p for p in paths if p.is_file() and p.resolve() != Path(__file__).resolve()]


def _lines():
    for path in _files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            yield path.relative_to(REPO), number, line
    block = json.loads((REPO / "config.json").read_text(encoding="utf-8")).get("edh", {})
    for number, line in enumerate(json.dumps(block, indent=2).splitlines(), 1):
        yield Path("config.json (edh block)"), number, line


def _repository_rules() -> list:
    path = REPO / "isaac-lab-arena-on-aws" / "tests" / "test_oss_hygiene.py"
    if not path.is_file():
        return []
    spec = importlib.util.spec_from_file_location("_arena_oss_hygiene", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.FORBIDDEN)


def _synthetic(hex_part: str) -> bool:
    """Placeholder ids repeat a few characters (0aaaaaaaaaaaaaaa1) or count up (0123456789abcdef0)."""
    return len(set(hex_part)) <= 3 or hex_part in ("0123456789abcdef0", "1234567890abcdef0")


def _public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    documentation = any(ip in ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))
    return ip.is_global and not documentation


def _hits(predicate) -> list:
    return [f"{path}:{number}: {line.strip()[:120]}" for path, number, line in _lines() if predicate(line)]


def test_the_repository_publication_rules_hold_for_the_edh_files():
    rules = _repository_rules()
    if not rules:
        pytest.skip("the repository's publication rules are not in this checkout")
    hits = _hits(lambda line: any(rx.search(line) for _, rx in rules))
    assert not hits, "internal markers in EDH files:\n" + "\n".join(hits)


def test_no_internal_register_ids():
    hits = _hits(lambda line: REGISTER_ID.search(line))
    assert not hits, "design-register ids in EDH files (describe the item in words instead):\n" + "\n".join(hits)


def test_no_real_looking_aws_ids_or_accounts():
    def leaks(line):
        ids = [m.group(1) for m in RESOURCE_ID.finditer(line)]
        line = CATALOG_MARKER.sub("", line)
        accounts = [a for a in ACCOUNT_ID.findall(line) if a not in PLACEHOLDER_ACCOUNTS]
        return any(not _synthetic(i) for i in ids) or bool(accounts)

    hits = _hits(leaks)
    assert not hits, "resource or account ids that look real (use placeholders):\n" + "\n".join(hits)


def test_no_public_ip_addresses():
    def leaks(line):
        return not VERSION_CONTEXT.search(line) and any(_public(a) for a in IPV4.findall(line))

    hits = _hits(leaks)
    assert not hits, "public IPv4 addresses (use 192.0.2.0/24 and the other documentation ranges):\n" + "\n".join(hits)


def _upstream_words() -> str:
    """Text of PAI's own files outside the EDH integration: names it uses are not environment names."""
    paths = [REPO / "README.md", *sorted((REPO / "pai").glob("*.py")),
             *[p for p in sorted((REPO / "pai" / "commands").glob("*.py")) if p.name != "edh.py"]]
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in paths if p.is_file())


def _local_environment_values() -> set:
    """Values of the environment on this computer that must never reach the repository."""
    values = set()
    from pai.edh.credentials import state_dir

    try:
        states = sorted(state_dir().glob("edh-*.json"))
    except OSError:
        states = []
    for path in states:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        cluster = path.name.split(".", 1)[0]
        if cluster not in EXAMPLE_CLUSTERS:
            values.add(cluster)
        host = re.sub(r"^https://|[:/].*$", "", str(data.get("endpoint") or ""))
        if host and not host.endswith("example.com") and host not in ("127.0.0.1", "localhost"):
            values.add(host)
        user = str(data.get("user") or "")
        if len(user) >= 4 and user not in EXAMPLE_USERS:
            values.add(user)
    config = configparser.ConfigParser()
    try:
        config.read(os.path.expanduser(os.environ.get("AWS_CONFIG_FILE") or "~/.aws/config"))
    except configparser.Error:
        pass
    for section in config.sections():
        name = section.split(" ", 1)[1] if section.startswith(("profile ", "sso-session ")) else ""
        if len(name) >= 6:
            values.add(name)
    upstream = _upstream_words()
    return {v for v in values if not re.search(r"(?<![\w-])" + re.escape(v) + r"(?![\w-])", upstream)}


def test_no_value_of_the_local_environment():
    values = _local_environment_values()
    patterns = [re.compile(r"(?<![\w./-])" + re.escape(v) + r"(?![\w./-])") for v in values]
    hits = _hits(lambda line: any(p.search(line) for p in patterns))
    assert not hits, ("values of this computer's EDH login or AWS profiles in EDH files (use placeholders such as "
                      "<cluster_id> and edh.example.com):\n" + "\n".join(hits))


def test_the_committed_edh_block_holds_no_identifying_value():
    block = json.loads((REPO / "config.json").read_text(encoding="utf-8"))["edh"]
    for key in ("clusterId", "endpoint", "user", "caBundle", "tlsPinSha256", "region", "awsProfile", "tokenSecretId",
                "softwareStackId"):
        assert block.get(key) == "", f"edh.{key} must stay empty in the committed config.json"
    assert block.get("reserved") == {} and block.get("batch") == {}
    for key in ("runs", "eks", "catalog"):  # written by `pai edh init --refresh` in a team's own fork only
        assert block.get(key) in (None, {}), f"edh.{key} must stay empty in the committed config.json"


def test_the_scan_covers_the_edh_files_and_recognizes_leaks():
    scanned = {str(p.relative_to(REPO)) for p in _files()}
    assert {"pai/edh/cmd_login.py", "pai/edh/scopes/user.json", "edh-on-aws/README.md",
            "edh-on-aws/docs/onboarding.md", "tests/edh/test_login.py"} <= scanned
    assert REGISTER_ID.search("as decided in D-28") and not REGISTER_ID.search("bundle step OP-N10, N-1 rollback")
    assert RESOURCE_ID.search("cr-0" + "4f3a9c2e7b1d5a8f") and _synthetic("0aaaaaaaaaaaaaaa1")
    assert not RESOURCE_ID.search("subnet-1aaaaaaaaaaaaaa02 ami-1fedcba9876543210")
    assert _public("8.8.4.4") and not _public("192.0.2.10") and not _public("10.30.0.0")
    assert VERSION_CONTEXT.search("opencv-python==5.1.0.95") and not VERSION_CONTEXT.search("8.8.4.4")
    assert REGISTER_ID.search("per J-12") and not ACCOUNT_ID.findall(CATALOG_MARKER.sub("", "v1/3/123456789012"))


def test_the_local_environment_values_come_from_the_login_state_and_the_aws_profiles(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "edh-zz9.json").write_text(json.dumps({"cluster_id": "edh-zz9", "user": "someone7",
                                                    "endpoint": "https://portal.zz9.invalid"}))
    (state / "edh-example.json").write_text(json.dumps({"user": "jdoe", "endpoint": "https://edh.example.com"}))
    aws = tmp_path / "aws-config"
    aws.write_text("[default]\nregion = eu-west-1\n[profile team-sandbox-admin]\n[profile physical-ai]\n")
    monkeypatch.setenv("PAI_EDH_STATE_DIR", str(state))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws))
    values = _local_environment_values()
    assert {"edh-zz9", "someone7", "portal.zz9.invalid", "team-sandbox-admin"} <= values
    assert not values & {"edh-example", "jdoe", "edh.example.com", "default"}
    assert "physical-ai" not in values, "names the toolchain itself uses are not environment names"
