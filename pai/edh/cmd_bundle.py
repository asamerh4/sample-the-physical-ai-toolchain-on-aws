"""`pai edh admin bundle render|verify` and `pai edh admin tls-pin`: the one-time setup and the TLS pin.

PAI's Terraform (``edh-on-aws/infra``) never writes anything that EDH owns. It renders the one-time setup instead:
a runbook, a JSON step list (bundle format ``pai-edh-operator-bundle/1``) and the inputs of ``edh-on-aws/operator``,
the Terraform root for the AWS steps on the EDH side. Whoever installs EDH and PAI applies the steps once, with
admin rights; there is no ongoing operator role, users then do everything themselves. These commands render the
files and check the result.

    pai edh admin bundle render            write the bundle files from `terraform output` into
                                           edh-on-aws/infra/build/ (Git ignores that directory)
    pai edh admin bundle verify            check the newest bundle file: format, digest, step ids, no secrets
    pai edh admin bundle verify --aws      also check, read-only with your AWS credentials (SigV4), that every
                                           AWS step of the setup is done: exit code 9 names what is missing
    pai edh admin tls-pin --from-acm ARN   print the SHA-256 pin of the EDH portal certificate (edh.tlsPinSha256)

`verify --aws` checks the guardrail twice: by its attachment and content (OP-I1), and by IAM policy simulation of
EDH's controller role against a capacity reservation of the bundle's account and Region (OP-I1.1). A launch must be
denied without the desktop tag pai:capacity-use=edh-desktops and allowed with it, and cancelling, modifying or
re-tagging the reservation must stay denied. The simulation reads policies only.

Steps are required, recommended or optional (``optional``: PAI images and stacks, hardening). An optional step that
waits for inputs never fails the final verification.

Nothing here changes AWS or EDH: render writes local files only, verify and tls-pin only read.

The digest is ``sha256`` over the bundle without ``schema``, ``revision`` and ``digest``, serialized as Terraform's
``jsonencode`` does (sorted keys, no spaces, ``<``, ``>`` and ``&`` escaped). ``canonical_json`` reproduces it.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import unquote

import click

SCHEMA = "pai-edh-operator-bundle/1"
HEADER_KEYS = ("schema", "revision", "digest")
BODY_KEYS = ("edh", "inputs", "pai", "steps", "teardown", "upgrade")
STEP_ID_RE = re.compile(r"^OP-([NPICATU])([0-9]+)(?:\.([0-9]+))?$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SECTION_FAMILIES = {"steps": frozenset("NPICA"), "teardown": frozenset("T"), "upgrade": frozenset("U")}
REQUIRED_FAMILIES = ("N", "I", "C", "A", "T", "U")
PHASES = frozenset({"network", "peering", "iam", "edh_config", "account"})

# Terraform output names and the file each one is written to (the same names edh-on-aws/infra uses).
OUTPUTS = {
    "json": ("operator_bundle_json", ".bundle.json"),
    "markdown": ("operator_bundle_markdown", ".bundle.md"),
    "tfvars": ("operator_tfvars_json", ".operator.tfvars.json"),
}
FILE_MODE = 0o640
DIR_MODE = 0o750

# Steps that `verify --aws` checks by effect. The others are EDH configuration (checked by `pai edh doctor` with
# an EDH token) or attested by the account administrator; they are listed as "manual".
AWS_STEPS = ("OP-N1", "OP-N2", "OP-N3", "OP-N4", "OP-N8", "OP-N9", "OP-N10", "OP-P1", "OP-P2", "OP-I1", "OP-I1.1",
             "OP-I2", "OP-I3", "OP-I4")

# The two tags of every capacity reservation that backs reserved desktops (edh-on-aws/infra, odcr.tf). The
# guardrail exempts launches into a reservation from its launch denial only while it carries both.
DESKTOP_RESERVATION_TAGS = {"pai:protected": "true", "pai:capacity-use": "edh-desktops"}
# What EDH's roles must never do to a desktop reservation, exemption or not (OP-I1.1).
RESERVATION_CHANGE_ACTIONS = ("ec2:CancelCapacityReservation", "ec2:ModifyCapacityReservation", "ec2:CreateTags",
                              "ec2:DeleteTags")

# Material that never belongs in a bundle. Checked on the raw file, so nothing secret is ever echoed back.
SECRET_PATTERNS = (
    ("an EDH API token", re.compile(r"\bedh_[A-Za-z0-9_-]{20,}")),
    ("an AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("a password field", re.compile(r"\"(?:password|passwd|secret|token)\"\s*:", re.IGNORECASE)),
    ("an AWS secret access key", re.compile(r"aws_secret_access_key", re.IGNORECASE)),
)

PASS, FAIL, WARN, SKIP, PENDING, MANUAL = "pass", "fail", "warn", "skip", "pending", "manual"
_DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedAccess",
           "AuthFailure", "InvalidClientTokenId", "ExpiredToken", "ExpiredTokenException"}
RESERVATION_WARN_DAYS = 14

EXIT_OK, EXIT_USAGE, EXIT_AUTH, EXIT_EDH_ERROR, EXIT_CHECKS_FAILED = 0, 2, 3, 5, 9


class BundleError(Exception):
    """The bundle cannot be used at all (missing, unreadable, other format, other cluster): exit code 2."""

    def __init__(self, message: str, hint: str | None = None, code: int = EXIT_USAGE):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


# --------------------------------------------------------------------------------------------------- digest

def _go_string(text: str) -> str:
    """A JSON string as Go's encoding/json writes it (Terraform's jsonencode): HTML characters escaped."""
    encoded = json.dumps(text, ensure_ascii=False)
    return (encoded.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def canonical_json(value: Any) -> str:
    """Serialize like Terraform's jsonencode: sorted object keys, no whitespace, Go string escaping."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    if isinstance(value, str):
        return _go_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, Mapping):
        return "{" + ",".join(f"{_go_string(str(k))}:{canonical_json(value[k])}" for k in sorted(value, key=str)) + "}"
    raise TypeError(f"cannot serialize {type(value).__name__}")


def bundle_body(doc: Mapping) -> dict:
    return {k: v for k, v in doc.items() if k not in HEADER_KEYS}


def bundle_digest(doc: Mapping) -> str:
    """``sha256:<hex>`` of the bundle body, exactly as edh-on-aws/infra computes it."""
    return "sha256:" + hashlib.sha256(canonical_json(bundle_body(doc)).encode("utf-8")).hexdigest()


def policy_digest(document: Any) -> str:
    """Hex SHA-256 of a policy document in Terraform's canonical form (as in policy_attachments[].policy_sha256)."""
    if isinstance(document, str):
        text = document.strip()
        if text.startswith("%7B") or text.startswith("%7b"):
            text = unquote(text)
        document = json.loads(text)
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------- structure

def _check(key: str, status: str, message: str, step_id: str | None = None, required: bool = False,
           remediation: str | None = None, optional: bool = False, **details: Any) -> dict:
    item = {"key": key, "step_id": step_id, "status": status, "required": bool(required), "message": message}
    if optional:
        item["optional"] = True  # PAI images and stacks, hardening: nothing else depends on the step
    if remediation:
        item["remediation"] = remediation
    if details:
        item["details"] = details
    return item


def iter_steps(doc: Mapping) -> Iterable[tuple[str, Mapping]]:
    for section in SECTION_FAMILIES:
        for step in doc.get(section) or []:
            if isinstance(step, Mapping):
                yield section, step


def scan_for_secrets(raw: str) -> list[str]:
    """Names of the secret-like patterns found in the raw bundle text (never the matches themselves)."""
    return [label for label, rx in SECRET_PATTERNS if rx.search(raw)]


def validate_bundle(doc: Any, raw: str | None = None) -> list[dict]:
    """Structural checks of a bundle document. Raises BundleError for a document of another format."""
    if not isinstance(doc, Mapping):
        raise BundleError("The bundle is not a JSON object.")
    if doc.get("schema") != SCHEMA:
        raise BundleError(f"Unsupported bundle format {doc.get('schema')!r}; expected {SCHEMA}.",
                          hint="Render the bundle again with this version of pai: pai edh admin bundle render")
    checks: list[dict] = []
    missing = [k for k in HEADER_KEYS + BODY_KEYS if k not in doc]
    if missing:
        checks.append(_check("bundle.fields", FAIL, "Missing fields: " + ", ".join(missing) + "."))
        return checks
    revision = doc.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        checks.append(_check("bundle.revision", FAIL, f"revision must be a whole number of at least 1, not {revision!r}."))
    digest = doc.get("digest")
    if not isinstance(digest, str) or not DIGEST_RE.match(digest):
        checks.append(_check("bundle.digest", FAIL, "digest must be sha256:<64 hex characters>."))
    else:
        actual = bundle_digest(doc)
        if actual != digest:
            checks.append(_check("bundle.digest", FAIL, "The content does not match its digest: the file was edited or "
                                 "damaged after rendering.", remediation="Render it again: pai edh admin bundle render",
                                 expected=digest, actual=actual))
        else:
            checks.append(_check("bundle.digest", PASS, "The digest matches the content."))

    problems: list[str] = []
    seen: dict[str, str] = {}
    families: set[str] = set()
    for section, step in iter_steps(doc):
        sid = step.get("id")
        match = STEP_ID_RE.match(str(sid or ""))
        if not match:
            problems.append(f"{section}: invalid step id {sid!r}")
            continue
        families.add(match.group(1))
        if match.group(1) not in SECTION_FAMILIES[section]:
            problems.append(f"{sid} does not belong in {section}")
        if sid in seen:
            problems.append(f"duplicate step id {sid}")
        seen[sid] = section
        for field in ("title", "owner"):
            if not str(step.get(field) or "").strip():
                problems.append(f"{sid}: no {field}")
        if step.get("phase") not in PHASES:
            problems.append(f"{sid}: unknown phase {step.get('phase')!r}")
        for field in ("requires", "pending_inputs", "cli", "rollback"):
            if not isinstance(step.get(field, []), list):
                problems.append(f"{sid}: {field} must be a list")
        if step.get("required") and step.get("pending_inputs"):
            problems.append(f"{sid}: a step with pending inputs cannot be required")
        verify = step.get("verify") or {}
        if section == "steps" and step.get("required") and not (
                verify.get("doctor") or verify.get("terraform_check") or verify.get("commands")):
            problems.append(f"{sid}: a required step needs a verification")
    for section, step in iter_steps(doc):
        for dep in step.get("requires") or []:
            if dep not in seen:
                problems.append(f"{step.get('id')}: requires unknown step {dep}")
    absent = [f"OP-{f}*" for f in REQUIRED_FAMILIES if f not in families]
    if absent:
        problems.append("no steps of the families " + ", ".join(absent))
    checks.append(_check("bundle.steps", FAIL if problems else PASS,
                         "; ".join(problems) + "." if problems else f"{len(seen)} well-formed steps.",
                         problems=problems or None))

    found = scan_for_secrets(raw if raw is not None else json.dumps(doc))
    checks.append(_check("bundle.secrets", FAIL if found else PASS,
                         ("The bundle contains " + ", ".join(found) + ". A bundle must never carry secrets: "
                          "do not hand it over.") if found else "No token, key or password material."))
    return checks


def load_bundle(path: Path) -> tuple[dict, str]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise BundleError(f"Cannot read {path}: {exc.strerror or exc}.") from None
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise BundleError(f"{path} is not valid JSON ({exc.msg} at line {exc.lineno}).") from None
    return doc, raw


# ------------------------------------------------------------------------------------------------ files

def default_infra_dir() -> Path:
    try:
        from pai import config as pai_config  # walks up to the repository's config.json
    except FileNotFoundError:
        raise BundleError("Not inside a checkout of the PAI repository.",
                          hint="Pass --infra-dir <path to edh-on-aws/infra>.") from None
    return Path(pai_config.REPO_ROOT) / "edh-on-aws" / "infra"


def default_bundle_file(infra_dir: Path) -> Path:
    build = Path(infra_dir) / "build"
    candidates = sorted(build.glob("*.bundle.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise BundleError(f"No bundle in {build}.",
                          hint="Apply edh-on-aws/infra (it writes the bundle), or run: pai edh admin bundle render")
    return candidates[0]


def bundle_basename(doc: Mapping) -> str:
    prefix = str((doc.get("pai") or {}).get("prefix") or "")
    cluster = str((doc.get("edh") or {}).get("cluster_id") or "")
    name = f"{prefix}-{cluster}"
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9-]{0,80}$", name):
        raise BundleError(f"Cannot derive a file name from the bundle ({name!r}).")
    return name


def terraform_outputs(infra_dir: Path, runner: Callable[..., Any] | None = None) -> dict:
    """``terraform output -json`` of edh-on-aws/infra (local state or the configured backend; read only)."""
    runner = runner or subprocess.run
    terraform = shutil.which("terraform")
    if not terraform:
        raise BundleError("terraform is not on PATH.", hint="Install Terraform 1.9 or later.")
    if not Path(infra_dir).is_dir():
        raise BundleError(f"{infra_dir} is not a directory.", hint="Pass --infra-dir <path to edh-on-aws/infra>.")
    try:
        proc = runner([terraform, f"-chdir={infra_dir}", "output", "-json"], capture_output=True, text=True,
                      timeout=300, check=False)
    except subprocess.TimeoutExpired:
        raise BundleError("terraform output did not finish within 5 minutes.", code=EXIT_EDH_ERROR) from None
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise BundleError("terraform output failed: " + (detail[-1] if detail else f"exit code {proc.returncode}"),
                          hint="Run `terraform init` and `terraform apply` in edh-on-aws/infra first.",
                          code=EXIT_EDH_ERROR)
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        raise BundleError("terraform output did not return JSON.", code=EXIT_EDH_ERROR) from None
    return data if isinstance(data, dict) else {}


def _git_ignored(path: Path) -> bool | None:
    git = shutil.which("git")
    if not git:
        return None
    try:
        proc = subprocess.run([git, "-C", str(path.parent), "check-ignore", "-q", str(path)],
                              capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None  # not a Git checkout


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def render_files(outputs: Mapping, out_dir: Path) -> tuple[dict, dict, list[str]]:
    """Write the three bundle files byte for byte as Terraform renders them. Returns (paths, document, warnings)."""
    values = {}
    for kind, (name, _suffix) in OUTPUTS.items():
        entry = outputs.get(name)
        value = entry.get("value") if isinstance(entry, Mapping) else None
        if not isinstance(value, str) or not value:
            raise BundleError(f"Terraform has no output {name} yet.",
                              hint="Apply edh-on-aws/infra first: terraform -chdir=edh-on-aws/infra apply")
        values[kind] = value
    try:
        doc = json.loads(values["json"])
    except ValueError:
        raise BundleError("operator_bundle_json is not valid JSON.", code=EXIT_EDH_ERROR) from None
    checks = validate_bundle(doc, values["json"])
    failed = [c for c in checks if c["status"] == FAIL]
    if failed:
        raise BundleError("The rendered bundle fails its own checks: " + " ".join(c["message"] for c in failed),
                          code=EXIT_CHECKS_FAILED)
    base = bundle_basename(doc)
    paths, warnings = {}, []
    for kind, (_name, suffix) in OUTPUTS.items():
        path = Path(out_dir) / f"{base}{suffix}"
        _write_atomic(path, values[kind])
        paths[kind] = str(path)
        if _git_ignored(path) is False:
            warnings.append(f"{path} is not ignored by Git. It holds account-specific ids: never commit it.")
    return paths, doc, warnings


def step_counts(doc: Mapping) -> dict:
    steps = [s for s in doc.get("steps") or [] if isinstance(s, Mapping)]
    return {
        "total": len(steps),
        "applicable": sum(1 for s in steps if s.get("applicable", True)),
        "required": sum(1 for s in steps if s.get("required")),
        "pending": sum(1 for s in steps if s.get("applicable", True) and s.get("pending_inputs")
                       and not s.get("optional")),
        "optional": sum(1 for s in steps if s.get("applicable", True) and s.get("optional")),
    }


def _pending_check(step: Mapping) -> dict:
    """A step that waits for inputs (a later bundle revision fills them in)."""
    optional = bool(step.get("optional"))
    return _check(f"step.{step.get('id')}", PENDING, ("Optional; waits for " if optional else "Waits for ") +
                  "; ".join(step.get("pending_inputs") or []) + ".", step.get("id"), bool(step.get("required")),
                  optional=optional)


# ------------------------------------------------------------------------------------------- AWS checks

def _aws_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        return str((response.get("Error") or {}).get("Code") or "")
    return type(exc).__name__


def _tags(resource: Mapping) -> dict:
    return {t.get("Key"): t.get("Value") for t in resource.get("Tags") or [] if isinstance(t, Mapping)}


def _overlaps(a: str, b: str) -> bool:
    try:
        return ipaddress.ip_network(a, strict=False).overlaps(ipaddress.ip_network(b, strict=False))
    except ValueError:
        return False


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) if value else None


class _Skip(Exception):
    """A check could not run (for example a missing read permission)."""


class AwsVerifier:
    """Read-only checks of the AWS steps of the one-time setup, by effect. ``session`` is a boto3 Session (or a
    stand-in)."""

    def __init__(self, doc: Mapping, session: Any, now: datetime | None = None):
        self.doc = doc
        self.session = session
        self.now = now or datetime.now(timezone.utc)
        self.region = str((doc.get("pai") or {}).get("region") or "")
        self.inputs = doc.get("inputs") or {}
        self.edh = doc.get("edh") or {}
        self.prefix = str((doc.get("pai") or {}).get("prefix") or "")
        self._clients: dict[str, Any] = {}
        self._pai_subnets: list[dict] | None = None
        self.reserved: list[dict] = []

    # -- plumbing
    def client(self, name: str):
        if name not in self._clients:
            self._clients[name] = self.session.client(name, region_name=self.region or None)
        return self._clients[name]

    def call(self, service: str, operation: str, **kwargs):
        try:
            return getattr(self.client(service), operation)(**kwargs)
        except Exception as exc:  # noqa: BLE001 - every AWS failure becomes a reported, named skip
            code = _aws_code(exc)
            if code in _DENIED:
                raise _Skip(f"not allowed to call {service}:{_action(operation)} ({code})") from None
            if type(exc).__name__ in ("NoCredentialsError", "PartialCredentialsError"):
                raise
            raise _Skip(f"{service}:{_action(operation)} failed ({code or type(exc).__name__})") from None

    def paginate(self, service: str, operation: str, key: str, **kwargs) -> list:
        """All pages: EC2 style (NextToken) and IAM style (IsTruncated and Marker)."""
        items, args = [], dict(kwargs)
        for _ in range(100):
            page = self.call(service, operation, **args)
            items += page.get(key) or []
            if page.get("NextToken"):
                args["NextToken"] = page["NextToken"]
            elif page.get("IsTruncated") and page.get("Marker"):
                args["Marker"] = page["Marker"]
            else:
                break
        return items

    # -- dispatch
    def run(self) -> list[dict]:
        checks = []
        for step in self.doc.get("steps") or []:
            if not isinstance(step, Mapping) or not step.get("applicable", True):
                continue
            sid = step.get("id")
            required = bool(step.get("required"))
            optional = bool(step.get("optional"))
            if step.get("pending_inputs"):
                checks.append(_pending_check(step))
                continue
            handler = getattr(self, "check_" + sid.replace("-", "_").replace(".", "_").lower(), None)
            if sid not in AWS_STEPS or handler is None:
                checks.append(_check(f"step.{sid}", MANUAL, f"{step.get('title')}{' (optional)' if optional else ''}: "
                                     "not checkable with AWS reads (EDH configuration or an attestation).", sid,
                                     required, optional=optional))
                continue
            try:
                status, message, extra = handler(step)
            except _Skip as skip:
                status, message, extra = SKIP, f"Not verified: {skip}.", {}
            if status == FAIL and not required:
                status = WARN
            remediation = None
            if status in (FAIL, WARN):
                remediation = (step.get("cli") or [step.get("title")])[0]
            checks.append(_check(f"step.{sid}", status, message, sid, required, remediation, optional, **extra))
        checks += self.check_capacity_reservations()
        return checks

    # -- network
    def check_op_n1(self, step):
        vpc, cidr = self.edh.get("vpc_id"), self.inputs.get("pai_secondary_cidr")
        vpcs = self.call("ec2", "describe_vpcs", VpcIds=[vpc]).get("Vpcs") or []
        assoc = [a for v in vpcs for a in v.get("CidrBlockAssociationSet") or [] if a.get("CidrBlock") == cidr]
        state = ((assoc[0].get("CidrBlockState") or {}).get("State")) if assoc else None
        if state == "associated":
            return PASS, f"{cidr} is associated with {vpc}.", {}
        return FAIL, f"{cidr} is not associated with {vpc} (state: {state or 'none'}).", {}

    def _subnets(self) -> list[dict]:
        if self._pai_subnets is None:
            self._pai_subnets = self.paginate(
                "ec2", "describe_subnets", "Subnets",
                Filters=[{"Name": "vpc-id", "Values": [self.edh.get("vpc_id")]},
                         {"Name": "tag:pai:network", "Values": [self.prefix]}])
        return self._pai_subnets

    def check_op_n2(self, step):
        planned = self.inputs.get("pai_subnets") or []
        found = {s.get("AvailabilityZone"): s for s in self._subnets()}
        problems = []
        for p in planned:
            s = found.get(p.get("az"))
            if not s:
                problems.append(f"no PAI subnet in {p.get('az')}")
                continue
            tags = _tags(s)
            if s.get("CidrBlock") != p.get("cidr"):
                problems.append(f"{s.get('SubnetId')} has {s.get('CidrBlock')}, expected {p.get('cidr')}")
            if s.get("MapPublicIpOnLaunch"):
                problems.append(f"{s.get('SubnetId')} assigns public IP addresses")
            if tags.get("pai:protected") != "true":
                problems.append(f"{s.get('SubnetId')} is not tagged pai:protected=true")
            if any(str(k).startswith("edh:") for k in tags):
                problems.append(f"{s.get('SubnetId')} carries an edh: tag key")
        if problems:
            return FAIL, "; ".join(problems) + ".", {}
        return PASS, f"{len(planned)} private PAI subnets, tagged pai:protected.", {}

    def check_op_n3(self, step):
        subnets = {s.get("SubnetId"): s.get("AvailabilityZone") for s in self._subnets()}
        if not subnets:
            return FAIL, "No PAI subnets found.", {}
        expected = (self.inputs.get("egress") or {}).get("nat_gateway_id_by_az") or {}
        tables = self.paginate("ec2", "describe_route_tables", "RouteTables",
                               Filters=[{"Name": "association.subnet-id", "Values": sorted(subnets)}])
        by_subnet = {a.get("SubnetId"): t for t in tables for a in t.get("Associations") or [] if a.get("SubnetId")}
        problems = []
        for subnet, az in sorted(subnets.items()):
            table = by_subnet.get(subnet)
            if not table:
                problems.append(f"{subnet} has no explicit PAI route table")
                continue
            routes = table.get("Routes") or []
            default = [r for r in routes if r.get("DestinationCidrBlock") == "0.0.0.0/0"]
            if any(str(r.get("GatewayId") or "").startswith("igw-") for r in routes):
                problems.append(f"{table.get('RouteTableId')} routes to an internet gateway")
            if not default or default[0].get("NatGatewayId") != expected.get(az):
                problems.append(f"{table.get('RouteTableId')} does not send 0.0.0.0/0 to {expected.get(az)}")
        if problems:
            return FAIL, "; ".join(problems) + ".", {}
        return PASS, "Every PAI subnet routes 0.0.0.0/0 to EDH's NAT gateway, none to an internet gateway.", {}

    def check_op_n4(self, step):
        wanted = set((self.inputs.get("s3_endpoint") or {}).get("route_table_ids") or [])
        endpoints = self.paginate("ec2", "describe_vpc_endpoints", "VpcEndpoints", Filters=[
            {"Name": "vpc-id", "Values": [self.edh.get("vpc_id")]},
            {"Name": "service-name", "Values": [f"com.amazonaws.{self.region}.s3"]},
            {"Name": "vpc-endpoint-type", "Values": ["Gateway"]}])
        covered = {rt for e in endpoints for rt in e.get("RouteTableIds") or []}
        missing = sorted(wanted - covered)
        if missing:
            return FAIL, "No S3 gateway endpoint on " + ", ".join(missing) + ".", {}
        return PASS, "The PAI route tables have an S3 gateway endpoint.", {}

    def check_op_n8(self, step):
        plist = self.inputs.get("clients_prefix_list") or {}
        entries = self.paginate("ec2", "get_managed_prefix_list_entries", "Entries", PrefixListId=plist.get("id"))
        present = {e.get("Cidr") for e in entries}
        missing = [e.get("cidr") for e in plist.get("entries") or [] if e.get("cidr") not in present]
        if missing:
            return FAIL, f"{plist.get('name')} lacks " + ", ".join(missing) + ".", {}
        return PASS, f"{plist.get('name')} holds the PAI client entries.", {}

    def check_op_n9(self, step):
        if self.edh.get("topology") == "peered":
            cidrs = list((self.inputs.get("peering") or {}).get("pai_vpc_cidrs") or [])
        else:
            cidrs = [c for c in [self.inputs.get("pai_secondary_cidr")] if c]
        lists = self.paginate("ec2", "describe_managed_prefix_lists", "PrefixLists",
                              Filters=[{"Name": "prefix-list-name", "Values": ["edh-*-VPC-IP_V4"]}])
        hits = []
        for plist in lists:
            entries = self.paginate("ec2", "get_managed_prefix_list_entries", "Entries",
                                    PrefixListId=plist.get("PrefixListId"))
            for entry in entries:
                if any(_overlaps(entry.get("Cidr", ""), c) for c in cidrs):
                    hits.append(f"{plist.get('PrefixListName')} contains {entry.get('Cidr')}")
        if hits:
            return FAIL, "An EDH cluster trusts PAI hosts: " + "; ".join(hits) + ".", {"hits": hits}
        return PASS, f"No EDH trusted-VPC list ({len(lists)} checked) overlaps " + ", ".join(cidrs) + ".", {}

    def check_op_p1(self, step):
        pcx = (self.inputs.get("peering") or {}).get("connection_id")
        conns = self.call("ec2", "describe_vpc_peering_connections",
                          VpcPeeringConnectionIds=[pcx]).get("VpcPeeringConnections") or []
        code = ((conns[0].get("Status") or {}).get("Code")) if conns else None
        if code == "active":
            return PASS, f"{pcx} is active.", {}
        return FAIL, f"{pcx} is {code or 'not found'}.", {}

    def check_op_p2(self, step):
        peering = self.inputs.get("peering") or {}
        pcx, tables_wanted = peering.get("connection_id"), peering.get("edh_route_table_ids") or []
        tables = self.paginate("ec2", "describe_route_tables", "RouteTables", RouteTableIds=list(tables_wanted))
        missing = []
        for table in tables:
            routed = {r.get("DestinationCidrBlock") for r in table.get("Routes") or []
                      if r.get("VpcPeeringConnectionId") == pcx}
            missing += [f"{table.get('RouteTableId')} -> {c}" for c in peering.get("pai_vpc_cidrs") or []
                        if c not in routed]
        if missing:
            return FAIL, "Missing peering routes: " + ", ".join(missing) + ".", {}
        return PASS, "EDH's private route tables route the PAI VPC to the peering.", {}

    # -- IAM
    def _attachments(self, step_id: str) -> list[dict]:
        return [a for a in self.inputs.get("policy_attachments") or [] if a.get("step_id") == step_id]

    def _check_attachments(self, step_id: str):
        attachments = self._attachments(step_id)
        if not attachments:
            return FAIL, "The bundle lists no policy for this step.", {}
        problems, notes, digests = [], [], {}
        for a in attachments:
            arns = {p.get("PolicyArn") for p in self.paginate("iam", "list_attached_role_policies",
                                                               "AttachedPolicies", RoleName=a.get("role_name"))}
            name = str(a.get("policy_arn", "")).rsplit("/", 1)[-1]
            if a.get("policy_arn") not in arns:
                (problems if a.get("required", True) else notes).append(
                    f"{name} is not attached to {a.get('role_name')}" + ("" if a.get("required", True) else
                                                                          " (recommended)"))
            stale = [p.rsplit("/", 1)[-1] for p in a.get("superseded_policy_arns") or [] if p in arns]
            if stale:
                notes.append(f"superseded {', '.join(stale)} still attached to {a.get('role_name')}: detach it "
                             "once the current revision is verified")
            if a.get("policy_sha256") and a.get("policy_arn") not in digests:
                digests[a["policy_arn"]] = a["policy_sha256"]
        for arn, expected in digests.items():
            policy = self.call("iam", "get_policy", PolicyArn=arn).get("Policy") or {}
            version = self.call("iam", "get_policy_version", PolicyArn=arn,
                                VersionId=policy.get("DefaultVersionId")).get("PolicyVersion") or {}
            if policy_digest(version.get("Document")) != expected:
                problems.append(f"{arn.rsplit('/', 1)[-1]} no longer has the reviewed content (policy_sha256)")
        if problems:
            return FAIL, "; ".join(problems + notes) + ".", {}
        if notes:
            return WARN, "; ".join(notes) + ".", {}
        return PASS, "Attached: " + ", ".join(sorted({a.get("role_name") for a in attachments})) + \
            "; content matches the bundle.", {}

    def check_op_i1(self, step):
        return self._check_attachments("OP-I1")

    def check_op_i2(self, step):
        return self._check_attachments("OP-I2")

    def check_op_i3(self, step):
        """The PAI desktop policies on EDH's desktop role (the read-only ECR policy for containers, the desktop
        software read policy), each with its reviewed content."""
        return self._check_attachments("OP-I3")

    def check_op_i4(self, step):
        """The optional run-records read policy on EDH's desktop role, with its reviewed content."""
        return self._check_attachments("OP-I4")

    def _simulate(self, role_arn: str, actions: Iterable[str], resource: str, tags: Mapping[str, str]) -> dict:
        """IAM policy simulation of role_arn on one resource whose tags are given as context: action -> decision."""
        context = [{"ContextKeyName": f"aws:ResourceTag/{k}", "ContextKeyValues": [str(v)], "ContextKeyType": "string"}
                   for k, v in tags.items()]
        page = self.call("iam", "simulate_principal_policy", PolicySourceArn=role_arn, ActionNames=list(actions),
                         ResourceArns=[resource], ContextEntries=context)
        return {r.get("EvalActionName"): r.get("EvalDecision") for r in page.get("EvaluationResults") or []}

    def check_op_i1_1(self, step):
        """The guardrail's reservation rules, by simulation: launches only with the desktop tag, never changes."""
        role_arn = str(self.edh.get("controller_role_arn") or "")
        parts = role_arn.split(":")
        if len(parts) < 6 or parts[0] != "arn" or parts[2] != "iam" or not parts[1]:
            raise _Skip("the bundle names no ARN of EDH's controller role")
        account = str((self.doc.get("pai") or {}).get("account_id") or parts[4])
        # Everything comes from the bundle: partition, Region and account. The simulator takes the reservation's
        # tags from the context, so one synthetic reservation ARN stands for every reservation of the account.
        resource = f"arn:{parts[1]}:ec2:{self.region}:{account}:capacity-reservation/*"
        protected = {"pai:protected": DESKTOP_RESERVATION_TAGS["pai:protected"]}
        untagged = self._simulate(role_arn, ["ec2:RunInstances"], resource, protected).get("ec2:RunInstances")
        tagged = self._simulate(role_arn, ["ec2:RunInstances"], resource, DESKTOP_RESERVATION_TAGS).get(
            "ec2:RunInstances")
        changes = self._simulate(role_arn, RESERVATION_CHANGE_ACTIONS, resource, DESKTOP_RESERVATION_TAGS)
        details = {"role": role_arn, "resource": resource, "launch_without_desktop_tag": untagged,
                   "launch_with_desktop_tag": tagged, "changes": changes}
        problems = []
        if untagged != "explicitDeny":
            problems.append(f"a launch into a pai:protected reservation without pai:capacity-use=edh-desktops is "
                            f"{untagged or 'not evaluated'}, not explicitDeny: the guardrail is not in force on EDH's "
                            "controller role (OP-I1)")
        if tagged == "explicitDeny":
            problems.append("a launch into a reservation tagged pai:capacity-use=edh-desktops is denied: the attached "
                            "guardrail revision has no desktop exemption, so attach the current one (OP-I1)")
        elif tagged != "allowed":
            problems.append(f"a launch into a reservation tagged pai:capacity-use=edh-desktops is "
                            f"{tagged or 'not evaluated'}: EDH's own controller policy, a permissions boundary or a "
                            "service control policy refuses it, so reserved desktops cannot start")
        still_open = [a for a in RESERVATION_CHANGE_ACTIONS if changes.get(a) != "explicitDeny"]
        if still_open:
            problems.append(", ".join(still_open) + " on a desktop reservation " +
                            ("is" if len(still_open) == 1 else "are") + " not denied")
        if problems:
            return FAIL, "; ".join(problems) + ".", details
        return PASS, ("EDH's controller role may launch only into reservations tagged pai:capacity-use=edh-desktops, "
                      "and may not cancel, modify or re-tag them."), details

    def check_op_n10(self, step):
        bpa = self.inputs.get("vpc_block_public_access") or {}
        wanted = bpa.get("subnet_exclusions") or [
            {"subnet_id": s, "mode": "allow-bidirectional"} for s in bpa.get("candidate_subnet_ids") or []]
        options = self.call("ec2", "describe_vpc_block_public_access_options").get(
            "VpcBlockPublicAccessOptions") or {}
        mode = options.get("InternetGatewayBlockMode") or "off"
        if mode == "off":
            return PASS, "VPC Block Public Access is off in this Region: no exclusion is needed.", {"mode": mode}
        exclusions = self.paginate("ec2", "describe_vpc_block_public_access_exclusions",
                                   "VpcBlockPublicAccessExclusions", MaxResults=1000)
        active = [e for e in exclusions if e.get("State") in ("create-complete", "update-complete")]
        missing = []
        for w in wanted:
            ok = any(str(e.get("ResourceArn", "")).endswith(f":subnet/{w.get('subnet_id')}") and
                     e.get("InternetGatewayExclusionMode") == w.get("mode") for e in active)
            if not ok:
                missing.append(f"{w.get('subnet_id')} ({w.get('mode')})")
        if missing:
            return FAIL, (f"VPC Block Public Access ({mode}) has no exclusion for " + ", ".join(missing) +
                          ": EDH's internet-facing endpoints there are unreachable from the internet."), {"mode": mode}
        return PASS, f"VPC Block Public Access ({mode}): the subnets are excluded.", {"mode": mode}

    # -- capacity reservations (not a bundle step: checks the inputs of the "reserved" option)
    def check_capacity_reservations(self) -> list[dict]:
        entries = [r for r in self.inputs.get("capacity_reservations") or [] if r.get("id")]
        if not entries:
            return []
        try:
            found = {r.get("CapacityReservationId"): r for r in self.paginate(
                "ec2", "describe_capacity_reservations", "CapacityReservations",
                CapacityReservationIds=[r["id"] for r in entries])}
        except _Skip as skip:
            return [_check("capacity.reservations", SKIP, f"Not verified: {skip}.")]
        subnets_by_az = {p.get("az"): (p.get("subnet_ids") or [None])[0] for p in self.edh.get("private_subnets") or []}
        checks = []
        for entry in entries:
            rid = entry["id"]
            res = found.get(rid)
            if not res:
                checks.append(_check(f"capacity.{rid}", FAIL, f"{rid} was not found.", required=True))
                continue
            existing = entry.get("managed_by") == "existing"
            wanted = dict(entry.get("tags") or DESKTOP_RESERVATION_TAGS)
            problems, fixes = [], []
            tags = _tags(res)
            edh_keys = sorted(str(k) for k in tags if str(k).startswith("edh:"))
            if edh_keys:
                # EDH tags every reservation it creates with edh: keys; PAI never tags or uses those.
                problems.append("EDH created it (it carries " + ", ".join(edh_keys) + "), and PAI never uses EDH's "
                                "reservations")
                fixes.append("remove it from existing_capacity_reservation_ids" if existing else
                             "check who tagged it with EDH's keys")
            if res.get("InstanceMatchCriteria") != "targeted":
                problems.append("it is open, so any matching launch in the account consumes it")
                fixes.append("use a targeted reservation")
            if tags.get("pai:protected") != wanted.get("pai:protected"):
                problems.append("it is not tagged pai:protected=true, so the guardrail does not protect it")
            elif tags.get("pai:capacity-use") != wanted.get("pai:capacity-use"):
                problems.append("it is not tagged pai:capacity-use=edh-desktops, so once the guardrail is attached EDH "
                                "cannot launch reserved desktops into it")
            if any(tags.get(k) != v for k, v in wanted.items()) and not edh_keys:
                fixes.append("apply edh-on-aws/infra, which adds both tags" if existing else
                             "apply edh-on-aws/infra again, which restores the tags of the reservations it created")
            if res.get("State") != "active":
                problems.append(f"its state is {res.get('State')}")
            az = res.get("AvailabilityZone")
            subnet = subnets_by_az.get(az)
            if not subnet:
                problems.append(f"EDH has no private subnet in {az}")
            ends = res.get("EndDate")
            setting = {"capacityReservationId": rid, "subnetId": subnet, "instanceType": res.get("InstanceType"),
                       "endsAt": _iso(ends)}
            if not edh_keys:
                self.reserved.append(setting)
            if problems:
                fix = "; ".join(fixes)
                checks.append(_check(f"capacity.{rid}", FAIL, f"{rid}: " + "; ".join(problems) + ".", required=True,
                                     remediation=(fix[:1].upper() + fix[1:] + ".") if fix else None))
                continue
            soon = isinstance(ends, datetime) and ends - self.now < timedelta(days=RESERVATION_WARN_DAYS)
            message = (f"{rid}: targeted, tagged pai:protected and pai:capacity-use=edh-desktops, "
                       f"{res.get('AvailableInstanceCount')} of {res.get('TotalInstanceCount')} "
                       f"{res.get('InstanceType')} free in {az}")
            if soon:
                checks.append(_check(f"capacity.{rid}", WARN, message + f"; it ends {_iso(ends)}. Stopped desktops "
                                     "that still target it cannot start after that: extend it or move them off.",
                                     required=True))
            else:
                checks.append(_check(f"capacity.{rid}", PASS, message + (f", until {_iso(ends)}." if ends else "."),
                                     required=True))
        return checks


def _action(operation: str) -> str:
    return "".join(part.capitalize() for part in operation.split("_"))


def _aws_session(region: str | None, profile: str | None):
    import boto3  # lazy: keeps `pai --help` fast

    return boto3.session.Session(profile_name=profile or None, region_name=region or None)


# --------------------------------------------------------------------------------------------- outcome

def summarize(checks: list[dict], aws: bool, allow_pending: bool) -> tuple[dict, bool]:
    counts = {k: 0 for k in (PASS, FAIL, WARN, SKIP, PENDING, MANUAL)}
    failed = False
    for c in checks:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
        if c["status"] == FAIL:
            failed = True
        elif c["status"] == SKIP and c.get("required") and aws:
            failed = True  # a required step that could not be verified never passes
        elif c["status"] == PENDING and aws and not allow_pending and not c.get("optional"):
            failed = True  # an optional step (PAI images and stacks) may wait for inputs indefinitely
    return counts, failed


# -------------------------------------------------------------------------------------------- CLI glue

def _json_mode(ctx: click.Context, as_json: bool) -> bool:
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    env = os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json"
    return bool(as_json or obj.get("json") or env)


def _emit(ctx, command: str, json_mode: bool, data: Any, lines: list[str], warnings: list[str] | None = None,
          error: dict | None = None, code: int = EXIT_OK) -> None:
    warnings = list(warnings or [])
    if json_mode:
        try:
            from pai.edh.output import emit
            emit(data, "json", command=command, warnings=warnings, error=error, ok=error is None and code == 0)
        except ImportError:
            doc = {"schema": "pai.edh/v1", "command": command, "ok": error is None and code == 0, "data": data,
                   "warnings": warnings, "error": error}
            click.echo(json.dumps(doc, indent=2, default=str))
    else:
        for line in lines:
            click.echo(line)
        for warning in warnings:
            click.echo(f"warning: {warning}", err=True)
        if error:
            click.echo(f"error: {error.get('message')}", err=True)
            if error.get("hint"):
                click.echo(f"hint: {error['hint']}", err=True)
    if code:
        ctx.exit(code)


def _fail(ctx, command: str, json_mode: bool, exc: BundleError) -> None:
    names = {EXIT_USAGE: "usage", EXIT_AUTH: "auth", EXIT_EDH_ERROR: "edh-error", EXIT_CHECKS_FAILED: "checks-failed"}
    error = {"code": names.get(exc.code, "usage"), "exit": exc.code, "message": exc.message}
    if exc.hint:
        error["hint"] = exc.hint
    _emit(ctx, command, json_mode, None, [], error=error, code=exc.code)


def _symbol(status: str) -> str:
    return {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP", PENDING: "PENDING", MANUAL: "manual"}[status]


def _check_lines(checks: list[dict]) -> list[str]:
    lines = []
    for c in checks:
        label = c.get("step_id") or c["key"]
        lines.append(f"  {_symbol(c['status']):<8} {label:<9} {c['message']}")
        if c.get("remediation") and c["status"] in (FAIL, WARN):
            lines.append(f"  {'':<8} {'':<9} fix: {c['remediation']}")
    return lines


def _expected_cluster(ctx) -> str | None:
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    cluster = obj.get("cluster_id") or os.environ.get("PAI_EDH_CLUSTER")
    return str(cluster).strip() or None if cluster else None


# ------------------------------------------------------------------------------------------- commands

@click.group(name="bundle")
def bundle_group():
    """The one-time setup of edh-on-aws/infra: render it, check the file, check that it was applied.

    \b
    PAI never changes what EDH owns. edh-on-aws/infra renders the steps on the EDH side, which whoever
    installs EDH and PAI applies once, with admin rights (there is no ongoing operator role):
      pai edh admin bundle render          write the files into edh-on-aws/infra/build/
      pai edh admin bundle verify          check the newest bundle file
      pai edh admin bundle verify --aws    also check the AWS steps of the setup (read only; exit 9 if missing)
    """


@bundle_group.command(name="render")
@click.option("--infra-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="The edh-on-aws/infra directory (default: in this checkout).")
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Where to write the files (default: <infra-dir>/build, ignored by Git).")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document.")
@click.pass_context
def render_cmd(ctx, infra_dir, out_dir, as_json):
    """Write the bundle files from `terraform output` (no AWS or EDH change).

    Writes <prefix>-<cluster_id>.bundle.md (the runbook of the one-time setup), .bundle.json (the steps) and
    .operator.tfvars.json (the inputs of edh-on-aws/operator), byte for byte as Terraform renders them. Apply the
    setup once with admin rights on the EDH side, or hand the three files to whoever has them.
    """
    json_mode = _json_mode(ctx, as_json)
    try:
        infra = Path(infra_dir) if infra_dir else default_infra_dir()
        outputs = terraform_outputs(infra)
        paths, doc, warnings = render_files(outputs, Path(out_dir) if out_dir else infra / "build")
    except BundleError as exc:
        _fail(ctx, "admin.bundle.render", json_mode, exc)
        return
    counts = step_counts(doc)
    data = {"files": paths, "revision": doc.get("revision"), "digest": doc.get("digest"),
            "cluster_id": (doc.get("edh") or {}).get("cluster_id"), "steps": counts}
    lines = [
        f"Bundle revision {doc.get('revision')} for {(doc.get('edh') or {}).get('cluster_id')}, digest {doc.get('digest')}",
        f"  runbook  {paths['markdown']}",
        f"  steps    {paths['json']}",
        f"  inputs   {paths['tfvars']}  (for edh-on-aws/operator)",
        f"{counts['required']} required steps, {counts['pending']} waiting for inputs, {counts['optional']} optional.",
        "Next: apply the one-time setup in the runbook, once, with admin rights on the EDH side (or hand the three "
        "files to whoever has them, quoting the revision and digest). Then check it:",
        "  pai edh admin bundle verify --aws",
    ]
    _emit(ctx, "admin.bundle.render", json_mode, data, lines, warnings)


@bundle_group.command(name="verify")
@click.argument("bundle_file", required=False, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--aws", "aws", is_flag=True,
              help="Also check the AWS steps of the one-time setup, read only, with your AWS credentials.")
@click.option("--allow-pending", is_flag=True,
              help="With --aws: do not fail on required steps that wait for inputs (intermediate bundle "
                   "revisions). Optional steps never fail for that.")
@click.option("--profile", default=None, help="AWS profile for --aws (default: the standard credential chain).")
@click.option("--infra-dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Where to look for the newest bundle (default: edh-on-aws/infra in this checkout).")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document.")
@click.pass_context
def verify_cmd(ctx, bundle_file, aws, allow_pending, profile, infra_dir, as_json):
    """Check a bundle file, and with --aws whether the AWS steps of the one-time setup are done.

    BUNDLE_FILE defaults to the newest *.bundle.json in edh-on-aws/infra/build. Exit codes: 0 everything required
    passed; 2 the file cannot be used (missing, another format, another cluster); 9 a check failed.
    """
    json_mode = _json_mode(ctx, as_json)
    try:
        path = Path(bundle_file) if bundle_file else default_bundle_file(
            Path(infra_dir) if infra_dir else default_infra_dir())
        doc, raw = load_bundle(path)
        checks = validate_bundle(doc, raw)
        expected = _expected_cluster(ctx)
        cluster = (doc.get("edh") or {}).get("cluster_id")
        if expected and cluster != expected:
            raise BundleError(f"The bundle is for EDH cluster {cluster}, not {expected}.")
    except BundleError as exc:
        _fail(ctx, "admin.bundle.verify", json_mode, exc)
        return

    reserved: list[dict] = []
    structural_ok = not any(c["status"] == FAIL for c in checks)
    if aws and structural_ok:
        region = (doc.get("pai") or {}).get("region")
        try:
            verifier = AwsVerifier(doc, _aws_session(region, profile))
            checks += verifier.run()
            reserved = verifier.reserved
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ in ("NoCredentialsError", "PartialCredentialsError", "ProfileNotFound"):
                _fail(ctx, "admin.bundle.verify", json_mode, BundleError(
                    "No usable AWS credentials for --aws.", hint="Sign in with your AWS credentials (for example "
                    "aws sso login), or pass --profile.", code=EXIT_AUTH))
                return
            raise
    elif not aws:
        for step in doc.get("steps") or []:
            if isinstance(step, Mapping) and step.get("applicable", True) and step.get("pending_inputs"):
                checks.append(_pending_check(step))

    counts, failed = summarize(checks, aws, allow_pending)
    pai = doc.get("pai") or {}
    edh = doc.get("edh") or {}
    data = {"bundle": {"file": str(path), "revision": doc.get("revision"), "digest": doc.get("digest"),
                       "cluster_id": edh.get("cluster_id"), "prefix": pai.get("prefix"), "region": pai.get("region")},
            "checks": checks, "counts": counts, "reserved": reserved or None}
    lines = [f"Bundle {pai.get('prefix')} on {edh.get('cluster_id')}: revision {doc.get('revision')}, "
             f"{doc.get('digest')}"]
    lines += _check_lines(checks)
    for setting in reserved:
        lines.append("  reserved desktops (edh.reserved): " + json.dumps(setting, separators=(",", ":")))
    summary = ", ".join(f"{n} {k}" for k, n in counts.items() if n)
    lines.append(summary + "." if summary else "No checks.")
    if not aws:
        lines.append("Check the AWS steps of the one-time setup as well: pai edh admin bundle verify --aws")
    _emit(ctx, "admin.bundle.verify", json_mode, data, lines, code=EXIT_CHECKS_FAILED if failed else EXIT_OK)


@click.command(name="tls-pin")
@click.option("--from-acm", "acm_arn", default=None, metavar="ARN",
              help="ACM certificate ARN of the EDH portal (edh-on-aws/infra output cli_settings shows it).")
@click.option("--from-pem", "pem_file", default=None, type=click.Path(dir_okay=False, path_type=Path),
              help="A PEM file with the portal certificate, instead of ACM.")
@click.option("--region", default=None, help="AWS Region (default: the Region in the ARN).")
@click.option("--profile", default=None, help="AWS profile (default: the standard credential chain).")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document.")
@click.pass_context
def tls_pin(ctx, acm_arn, pem_file, region, profile, as_json):
    """Print the SHA-256 pin of the EDH portal certificate, for edh.tlsPinSha256.

    EDH's default portal certificate is self-signed and matches no host name, so the CLI identifies the server by
    this pin instead; TLS verification is never turned off. The certificate is public: reading it from AWS
    Certificate Manager needs acm:GetCertificate, nothing secret is read or printed.
    """
    json_mode = _json_mode(ctx, as_json)
    command = "admin.tls-pin"
    if bool(acm_arn) == bool(pem_file):
        _fail(ctx, command, json_mode, BundleError("Give exactly one of --from-acm ARN or --from-pem FILE."))
        return
    try:
        from pai.edh import tls
        from pai.edh.config import EdhConfigError
    except ImportError as exc:
        _fail(ctx, command, json_mode, BundleError(f"pai.edh.tls is not available ({exc}).", code=EXIT_EDH_ERROR))
        return
    try:
        if pem_file:
            text = Path(pem_file).read_text(encoding="utf-8")
            block = re.search(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", text)
            if not block:
                raise ValueError("no PEM certificate in the file")
            pin = tls.pin_from_pem(block.group(0))
            source = str(pem_file)
        else:
            pin = tls.pin_from_acm(acm_arn, region=region, profile=profile)
            source = acm_arn
    except EdhConfigError as exc:
        _fail(ctx, command, json_mode, BundleError(str(exc)))
        return
    except (OSError, ValueError) as exc:
        _fail(ctx, command, json_mode, BundleError(f"Cannot read a certificate: {exc}."))
        return
    except Exception as exc:  # noqa: BLE001 - AWS errors
        code = _aws_code(exc)
        if code in _DENIED or type(exc).__name__ in ("NoCredentialsError", "PartialCredentialsError", "ProfileNotFound"):
            _fail(ctx, command, json_mode, BundleError(
                f"Cannot read the certificate from ACM ({code or type(exc).__name__}).",
                hint="Needs AWS credentials with acm:GetCertificate on that certificate.", code=EXIT_AUTH))
            return
        _fail(ctx, command, json_mode, BundleError(f"ACM GetCertificate failed ({code or type(exc).__name__}).",
                                                   code=EXIT_EDH_ERROR))
        return
    data = {"tls_pin_sha256": pin, "source": source,
            "settings": {"config_key": "edh.tlsPinSha256", "environment": "PAI_EDH_TLS_PIN_SHA256"}}
    lines = [pin, "",
             "Use it for the EDH portal (until the portal has a trusted certificate, bundle step OP-C1):",
             f"  export PAI_EDH_TLS_PIN_SHA256={pin}",
             "  or set tlsPinSha256 in the edh block of your local config.json copy."]
    _emit(ctx, command, json_mode, data, lines)


def register(group: click.Group) -> None:
    """Register `admin bundle` and `admin tls-pin` on the `pai edh` group (reusing an existing `admin` group)."""
    admin = group.commands.get("admin")
    if not isinstance(admin, click.Group):
        admin = click.Group(name="admin", help="Administrator commands: the one-time setup, TLS pins, EDH users "
                                               "and software stacks (admin rights on EDH or AWS).")
        group.add_command(admin)
    admin.add_command(bundle_group)
    admin.add_command(tls_pin)


if __name__ == "__main__":  # pragma: no cover
    sys.exit("run through the pai CLI: pai edh admin bundle --help")
