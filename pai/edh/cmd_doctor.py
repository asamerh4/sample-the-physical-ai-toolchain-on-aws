"""`pai edh doctor`: read-only checks of the EDH integration.

Default checks use your EDH token: the endpoint, the TLS pin or CA bundle, the team settings that `pai edh
init` wrote, the token (validity, expiry, renewal, and whether its scope covers every `pai edh` command), the
EDH release, the desktop catalog (the stack `pai edh desktop create` uses: a PAI GPU stack, else EDH's default
Ubuntu 24.04 x86_64 stack; its profile and the single-GPU g6e and g7 sizes in it; project; budget), your
desktops, the Batch front door, the EKS front doors the team recorded (edh.eks) and the training-job catalog
(the lock, its sources and the readiness of every entry, through the same code path as `pai edh catalog`).

`--aws` adds checks under your own AWS credentials (SigV4, default credential chain): the cluster's SSM
parameters under /edh/<cluster_id>/ (and the team settings against them), the guardrail policy on EDH's roles
(with the exemption for reservations that back reserved desktops), PAI capacity reservations (targeted, tagged
pai:protected=true and, for desktops, pai:capacity-use=edh-desktops), VPC Block Public Access for the
subnets that hold EDH's internet-facing load balancers, and the PAI desktop software (the settings parameter, the
SSM documents and their runtime library, sharing, revisions and the log group; ``software.*``).

Nothing is created, changed or deleted. Every EDH call is a GET, every AWS call a Describe, Get, List or
Simulate call, and the token is not renewed (the client runs with ``auto_renew=False``). The token is never
printed; all output passes the redaction filter.

Command modules can declare the endpoints they call with a module-level
``REQUIRED_SCOPES = {"<command>": [("GET", "/api/...")]}``; the scope check merges those declarations into
``COMMAND_SCOPES``. Tests inject ``settings``, ``store``, ``client``, ``probes`` and ``aws_session``
through ``ctx.obj``.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import click

SCHEMA = "pai.edh/v1"
EXIT_CHECKS_FAILED = 9  # the `checks-failed` exit code of the pai edh output contract

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
STATUSES = (PASS, WARN, FAIL, SKIP)

SUPPORTED_RELEASE = re.compile(r"^26\.11\.")
TESTED_RELEASE = "26.11.0"
CLUSTER_ID_RE = re.compile(r"^edh-[A-Za-z0-9]{1,11}$")  # EDH's installer rule: 5 to 15 characters
EDH_USER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}$")  # EDH's own username rule
INSTANCE_SESSION_RE = re.compile(r":assumed-role/[^/]+/i-[0-9a-f]{8,17}$")

RENEW_WINDOW = _dt.timedelta(hours=72)  # the CLI renews within this window (credentials.renew_threshold);
                                        # tokens it cannot renew are reported this long before they expire
RESERVATION_WARN = _dt.timedelta(days=7)
CERT_WARN = _dt.timedelta(days=30)
DESKTOP_LIMIT = 4  # EDH's limit of Linux desktops per user
AVAILABILITY_OPTIONS = ("workday", "on-demand", "reserved")
ACTIVE_EXCLUSION_STATES = ("create-complete", "update-complete")
DEFAULT_BATCH_PREFIX = "pai-"

_DS = "/api/dcv/virtual_desktops"
_SHARING = "/api/dcv/session_sharing"
_BATCH = "/api/containers/batch"
_TOKENS = ("GET", "/api/user/tokens")
_STACKS = [("GET", "/api/user/resources_permissions"), ("GET", "/api/ldap/user")]
_SPECS = ("GET", f"{_DS}/instance_type_specs")
_LIST = ("GET", f"{_DS}/list")
_STATE = ("GET", f"{_DS}/session_state")
_JOBS = ("GET", f"{_BATCH}/jobs")

# Endpoints each `pai edh` command calls with the user's token ("{id}" stands for any value). EDH's stack
# lookup (GET /api/user/resources_permissions) calls GET /api/ldap/user with the caller's token, so every
# command that reads the catalog needs that path too. `pai edh login` and the administrator commands
# (`pai edh admin ...`) do not use the user's token and are not listed. The sharing changes (create, revoke,
# link) run on a one-time portal session, because EDH takes their user from the session, so only the reads
# before them need the token. pai/edh/scopes/user.json allows exactly what this table lists.
COMMAND_SCOPES: dict[str, list[tuple[str, str]]] = {
    "whoami / token list": [_TOKENS],
    "token renew (and automatic renewal)": [_TOKENS, ("GET", "/api/user/tokens/policy"),
                                            ("POST", "/api/user/tokens/{id}/renew")],
    "logout": [_TOKENS, ("DELETE", "/api/user/tokens/{id}")],
    "doctor": [_TOKENS, *_STACKS, ("GET", "/api/cost_management/budget"), _SPECS, _LIST],
    "desktop list / show": [_LIST],
    "desktop wait": [_STATE],
    "desktop create": [*_STACKS, _SPECS, _LIST, ("POST", f"{_DS}/create"), ("PUT", f"{_DS}/schedule")],
    "desktop start": [_LIST, _STATE, ("PUT", f"{_DS}/start")],
    "desktop stop": [_LIST, ("PUT", f"{_DS}/stop")],
    "desktop delete": [_LIST, ("DELETE", f"{_DS}/delete")],
    "desktop schedule": [_LIST, ("PUT", f"{_DS}/schedule")],
    "desktop resize (also the capacity fallback)": [_LIST, _SPECS, ("PUT", f"{_DS}/resize")],
    "desktop connect": [_LIST, ("GET", f"{_DS}/connection_file")],
    "share profiles": [("GET", f"{_SHARING}/profiles")],
    "share list": [_LIST, ("GET", f"{_SHARING}/grants")],
    "share grant (the change on a portal session)": [_LIST, ("GET", f"{_SHARING}/profiles"),
                                                     ("GET", f"{_SHARING}/users/search")],
    "share revoke (the change on a portal session)": [_LIST, ("GET", f"{_SHARING}/grants")],
    "share link (the change on a portal session)": [("GET", f"{_SHARING}/grants")],
    "batch queues": [("GET", f"{_BATCH}/job_queue")],
    "batch definitions": [("GET", f"{_BATCH}/job_definition")],
    "batch submit": [("GET", f"{_BATCH}/job_queue"), ("GET", f"{_BATCH}/job_definition"),
                     ("POST", f"{_BATCH}/job"), _JOBS],
    "batch list / show / logs": [_JOBS],
    "batch cancel": [_JOBS, ("DELETE", f"{_BATCH}/job")],
    "catalog / catalog show (readiness)": [("GET", f"{_BATCH}/job_definition"), ("GET", f"{_BATCH}/job_queue"),
                                           ("GET", "/api/containers/eks/list_clusters")],
    "run (Batch submit)": [("GET", f"{_BATCH}/job_definition"), ("GET", f"{_BATCH}/job_queue"),
                           ("POST", f"{_BATCH}/job"), _JOBS],
    "run --watch, runs list / show / watch / logs / artifacts / keep": [
        _JOBS, ("GET", f"{_BATCH}/job_definition"), ("GET", f"{_BATCH}/job_queue")],
    "runs rerun": [_JOBS, ("GET", f"{_BATCH}/job_definition"), ("GET", f"{_BATCH}/job_queue"),
                   ("POST", f"{_BATCH}/job")],
    "runs cancel": [_JOBS, ("DELETE", f"{_BATCH}/job")],
    "pipeline run / resume": [("GET", f"{_BATCH}/job_queue"), ("GET", f"{_BATCH}/job_definition"),
                              ("POST", f"{_BATCH}/job"), _JOBS],
    "pipeline status": [_JOBS],
    "pipeline cancel": [_JOBS, ("DELETE", f"{_BATCH}/job")],
    "price estimate without AWS credentials (desktop create and start, batch submit, run, pipeline run)": [
        _SPECS, ("GET", "/api/cost_management/pricing")],
}
CORE_COMMANDS = ("whoami / token list", "desktop list / show")
# The one wildcard pattern the CLI's scope document uses on purpose (renew and revoke a token by its id).
EXPECTED_WILDCARDS = {"/api/user/tokens/*"}
SCOPE_DOCUMENT = Path(__file__).resolve().parent / "scopes" / "user.json"

_LDAP_SCOPE_HINT = "unable to retrieve information for user"
_AWS_DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedAccess",
               "AuthorizationError"}
_TOKEN_RX = re.compile(r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{16,}")
_KV_RX = re.compile(r"(?i)\b(authtoken|x-amz-signature|password|token)=[^&\s#\"']+")

REMEDIATION_CONFIG = (
    "Sign in once with your team's values (written by `pai edh init`, or from your sign-in instructions); pai "
    "remembers them: `pai edh login --user <you> --endpoint https://<portal-host> --cluster-id <cluster-id> "
    "[--tls-pin <sha256>]` (or set PAI_EDH_ENDPOINT and PAI_EDH_CLUSTER). See edh-on-aws/docs/onboarding.md."
)
REMEDIATION_LOGIN = "Run `pai edh login`."
REMEDIATION_SCOPE = (
    "Run `pai edh login` again: it requests a new token with the current scope document (a token's scope "
    "cannot be widened later). For a token from PAI_EDH_TOKEN or the portal, create one with the scope that "
    "`pai edh token scope` prints."
)
REMEDIATION_RETRY = "Retry; if it persists, send the EDH request id to an EDH administrator."
REMEDIATION_STACK = (
    "Ask an EDH administrator to attach EDH's default Ubuntu 24.04 stack to the PAI desktop project (one-time "
    "setup step OP-C4.1), or set edh.softwareStackId."
)
REMEDIATION_INIT = "Run `pai edh init --cluster-id <cluster_id>` once per team (it reads EDH's own record, read only)."

# The PAI GPU profile that `pai edh admin stack create` manages, and the GPU families PAI desktops use first:
# their exact single-GPU sizes by default, multi-GPU sizes only on purpose.
PAI_GPU_PROFILE = "pai-gpu"
GPU_FAMILIES = ("g6e", "g7")
# AWS's published GPU counts of those families, used when EDH's instance type specs cannot be read.
PUBLISHED_GPUS = {
    "g6e": {"xlarge": 1, "2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "16xlarge": 1, "12xlarge": 4, "24xlarge": 4,
            "48xlarge": 8},
    "g7": {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "12xlarge": 2, "24xlarge": 4, "48xlarge": 8},
}
# The two tags of a capacity reservation that backs reserved desktops. The guardrail exempts EDH's launches into
# a pai:protected reservation only while it also carries the desktop tag; cancel, modify and re-tag stay denied.
DESKTOP_RESERVATION_TAGS = {"pai:protected": "true", "pai:capacity-use": "edh-desktops"}
RESERVATION_CHANGE_ACTIONS = ("ec2:CancelCapacityReservation", "ec2:ModifyCapacityReservation", "ec2:CreateTags",
                              "ec2:DeleteTags")


@dataclass
class Check:
    """One doctor result. ``details`` holds projected, non-secret values only."""

    key: str
    status: str
    message: str
    remediation: str = ""
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        out = {"key": self.key, "status": self.status, "message": self.message}
        if self.remediation:
            out["remediation"] = self.remediation
        if self.details:
            out["details"] = self.details
        return out


# ---------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------

def scrub(text) -> str:
    """Redact credentials from text: the shared redaction filter, plus a local second layer."""
    text = "" if text is None else str(text)
    try:
        from pai.edh.credentials import redact
    except ImportError:  # the local patterns below still apply
        redact = None
    if redact is not None:
        text = redact(text)
    text = _TOKEN_RX.sub("edh_[REDACTED]", text)
    return _KV_RX.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)


def _sentence(text: str) -> str:
    """Upper-case the first letter only (str.capitalize would lower-case names such as EDH)."""
    text = text.strip()
    if not text:
        return ""
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def _short(exc, limit: int = 300) -> str:
    text = exc if isinstance(exc, str) else (getattr(exc, "message", None) or str(exc) or type(exc).__name__)
    text = " ".join(scrub(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _field(obj, *names, default=None):
    """The first attribute or key of ``names`` that is set (settings are a dataclass, sub-blocks dicts)."""
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value not in (None, ""):
            return value
    return default


def _as_list(value) -> list:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value)]


def parse_time(value):
    """Parse a time into an aware UTC datetime; None when empty or unreadable."""
    if value in (None, ""):
        return None
    from pai.edh.credentials import parse_time as shared_parse_time

    try:
        return shared_parse_time(value)
    except (ValueError, TypeError):
        try:
            return shared_parse_time(str(value).strip().replace(" ", "T", 1))
        except (ValueError, TypeError):
            return None


def _iso(moment) -> str | None:
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def _human_delta(delta: _dt.timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{max(hours, 0):.0f} h" if hours < 48 else f"{hours / 24:.0f} days"


def split_endpoint(endpoint) -> tuple[str, str, int]:
    """(scheme, host, port) of the endpoint URL."""
    parts = urllib.parse.urlsplit(str(endpoint or "").strip())
    try:
        port = parts.port
    except ValueError:
        port = None
    return parts.scheme, parts.hostname or "", port or (443 if parts.scheme == "https" else 80)


def path_matches(path: str, pattern: str) -> bool:
    """EDH's rule: a trailing ``*`` matches as a prefix, every other pattern exactly."""
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


def _rules_allow(rules, method: str, path: str) -> bool:
    for pattern, methods in (rules or {}).items():
        if path_matches(path, str(pattern)):
            methods = [str(m).upper() for m in (methods or [])]
            if "*" in methods or method.upper() in methods:
                return True
    return False


def scope_allows(permissions, method: str, path: str) -> bool:
    """Evaluate a token permission document as EDH does: deny rules first, then allow rules."""
    if not isinstance(permissions, dict):
        return False
    concrete = path.replace("{id}", "1")
    if _rules_allow(permissions.get("deny"), method, concrete):
        return False
    return _rules_allow(permissions.get("allow"), method, concrete)


def command_scopes() -> dict:
    """The built-in table plus REQUIRED_SCOPES declared by loaded `pai edh` command modules."""
    table = dict(COMMAND_SCOPES)
    for name, module in sorted(sys.modules.items()):
        if name.startswith("pai.edh.cmd_") and module is not None:
            extra = getattr(module, "REQUIRED_SCOPES", None)
            if isinstance(extra, dict):
                for command, endpoints in extra.items():
                    table[str(command)] = [(str(m).upper(), str(p)) for m, p in endpoints]
    return table


def _front_door(path: str) -> str | None:
    """The container front door an EDH path belongs to: batch, eks (EKS jobs and the ECR catalogue) or None."""
    path = str(path)
    if path.startswith(f"{_BATCH}/") or path == _BATCH:
        return "batch"
    if path.startswith(("/api/containers/eks", "/api/containers/ecr")):
        return "eks"
    return None


def scope_document(path: Path = SCOPE_DOCUMENT) -> dict | None:
    """The scope document that `pai edh login` requests for users, or None when it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def classify_schedule(schedule) -> str:
    """workday, on-demand, always or custom for an EDH weekly schedule (dict or JSON string)."""
    from pai.edh import availability

    return availability.classify_schedule(schedule)


def _window(settings) -> tuple[int, int] | None:
    raw = _field(settings, "workday_window", default=(480, 1140))
    try:
        from pai.edh.config import parse_window

        return tuple(parse_window(raw))
    except (ValueError, TypeError):
        return None


def _format_window(window) -> str:
    return f"{window[0] // 60:02d}:{window[0] % 60:02d}-{window[1] // 60:02d}:{window[1] % 60:02d}"


def _allowed_types(profile: dict, arch) -> list[str]:
    raw = profile.get("allowed_instance_types")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, dict):
        if arch and arch in raw:
            return sorted(str(t) for t in raw.get(arch) or [])
        return sorted({str(t) for values in raw.values() for t in (values or [])})
    if isinstance(raw, list):
        return sorted(str(t) for t in raw)
    return []


def _size_key(instance_type: str) -> tuple:
    """Sort key for instance sizes of one family: large < xlarge < 2xlarge < ... < 48xlarge."""
    family, _, size = str(instance_type).partition(".")
    match = re.fullmatch(r"(\d*)xlarge", size)
    if match:
        return family, int(match.group(1) or 1), size
    return family, 0, size


def _reserved(settings) -> dict | None:
    raw = _field(settings, "reserved")
    if not isinstance(raw, dict) or not raw:
        return None
    return {"capacity_reservation_id": _field(raw, "capacity_reservation_id"),
            "subnet_id": _field(raw, "subnet_id"), "instance_type": _field(raw, "instance_type"),
            "ends_at": _field(raw, "ends_at")}


def _tags(resource) -> dict:
    """An AWS resource's tags as a dict."""
    return {str(t.get("Key")): t.get("Value") for t in (resource or {}).get("Tags") or [] if isinstance(t, dict)}


def _aws_code(exc) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return type(exc).__name__


def _is_feature_denied(exc) -> bool:
    try:
        from pai.edh.client import EdhFeatureUnavailable
    except ImportError:
        EdhFeatureUnavailable = ()  # noqa: N806
    return isinstance(exc, EdhFeatureUnavailable) or "feature not available" in _short(exc).lower()


def _is_private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _file_mode(path):
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except (OSError, TypeError):
        return None


def _parse_cert_time(value):
    if not value:
        return None
    try:
        return _dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(value), _dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _excluded(subnet_id, vpc_id, exclusions, modes) -> bool:
    for exclusion in exclusions:
        arn = str(exclusion.get("ResourceArn", ""))
        if exclusion.get("InternetGatewayExclusionMode") not in modes:
            continue
        if arn.endswith(f":subnet/{subnet_id}") or (vpc_id and arn.endswith(f":vpc/{vpc_id}")):
            return True
    return False


def _attached_policy_names(iam, role_name) -> list[str]:
    names, marker = [], None
    while True:
        kwargs = {"RoleName": role_name, **({"Marker": marker} if marker else {})}
        resp = iam.list_attached_role_policies(**kwargs)
        names.extend(p.get("PolicyName", "") for p in resp.get("AttachedPolicies") or [])
        if not resp.get("IsTruncated"):
            return names
        marker = resp.get("Marker")


def _pages(call, key, marker=False, **kwargs) -> list:
    """All items of a paginated AWS call (NextToken, or Marker/NextMarker for Elastic Load Balancing)."""
    items = []
    while True:
        resp = call(**kwargs)
        items.extend(resp.get(key) or [])
        token = resp.get("NextMarker") if marker else resp.get("NextToken")
        if not token:
            return items
        kwargs["Marker" if marker else "NextToken"] = token


# ---------------------------------------------------------------------------------------------------------
# Network and TLS probes (tests replace them)
# ---------------------------------------------------------------------------------------------------------

# A schedule change never releases a desktop from its reservation; these are the ways before the end date.
RESERVATION_END_FIX = ("Before the end date: extend the reservation; or have someone with EC2 rights set each stopped "
                       "pinned desktop to open (aws ec2 modify-instance-capacity-reservation-attributes --instance-id "
                       "<id> --capacity-reservation-specification CapacityReservationPreference=open); or delete the "
                       "desktops and create them again without --availability reserved (the home directory stays).")


class Probes:
    """DNS, TCP and TLS probes. The TLS probe sends no request: it completes the handshake with the shared
    TLS context (which checks a pin inside ``wrap_socket``) and reads the peer certificate."""

    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout

    def resolve(self, host: str, port: int) -> list[str]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return sorted({info[4][0] for info in infos})

    def connect(self, host: str, port: int) -> bool:
        with socket.create_connection((host, port), timeout=self.timeout):
            return True

    def tls(self, settings, host: str, port: int) -> dict:
        from pai.edh import tls as edh_tls

        context = edh_tls.ssl_context(settings)
        with socket.create_connection((host, port), timeout=self.timeout) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls_sock:
                fingerprint = edh_tls.check_peer(tls_sock, settings)
                parsed = tls_sock.getpeercert() or {}
                return {"sha256": fingerprint, "protocol": tls_sock.version(), "not_after": parsed.get("notAfter")}


# ---------------------------------------------------------------------------------------------------------
# The doctor
# ---------------------------------------------------------------------------------------------------------

class Doctor:
    """Runs the checks. Every dependency can be injected, which keeps the tests offline."""

    def __init__(self, settings, *, client=None, store=None, probes=None, aws_session=None,
                 settings_error=None, now=None):
        self.settings = settings
        self.settings_error = settings_error
        self.client = client
        self.store = store
        self.probes = probes or Probes()
        self.aws_session = aws_session
        self.now = now or _dt.datetime.now(_dt.timezone.utc)
        self.checks: list[Check] = []
        self.warnings: list[str] = []
        self.ctx_aws: dict = {}
        self._cache: dict = {}
        self._permissions = None
        self._api_release = None
        self._team = False

    # -- bookkeeping ---------------------------------------------------------------------------------------
    def add(self, key, status, message, remediation="", **details) -> Check:
        check = Check(key, status, scrub(message), scrub(remediation),
                      {k: v for k, v in details.items() if v is not None})
        self.checks.append(check)
        return check

    def skip(self, keys, reason: str) -> None:
        for key in keys:
            self.add(key, SKIP, reason)

    def counts(self) -> dict:
        return {status: sum(1 for c in self.checks if c.status == status) for status in STATUSES}

    @property
    def failed(self) -> bool:
        return any(c.status == FAIL for c in self.checks)

    def _get(self, path, params=None):
        """GET through the shared client, cached; returns (message, error)."""
        key = (path, json.dumps(params or {}, sort_keys=True))
        if key not in self._cache:
            try:
                self._cache[key] = (self.client.request("GET", path, params=params), None)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a check result
                self._cache[key] = (None, exc)
        return self._cache[key]

    def _allows(self, method, path) -> bool:
        """True when the token's scope allows the call, or when the scope is unknown (then try it)."""
        return self._permissions is None or scope_allows(self._permissions, method, path)

    # -- run -----------------------------------------------------------------------------------------------
    def run(self, aws: bool = False) -> list[Check]:
        self.checks = []
        if self.settings is None:
            reason = _short(self.settings_error) if self.settings_error else "no EDH settings"
            self.add("cfg.resolve", FAIL, f"EDH settings could not be loaded: {reason}", REMEDIATION_CONFIG)
            return self.checks
        record, token_problem = self._lookup_token()
        self.settings = self._effective_settings(record)
        endpoint_ok = self.check_config()
        self.check_team()
        if endpoint_ok:
            reachable = self.check_network()
        else:
            reachable = False
            self.skip(["net.reach"], "no valid endpoint")
        if reachable:
            tls_ok = self.check_tls()
        else:
            tls_ok = False
            self.skip(["tls.verify"], "the endpoint is not reachable")
        record = self.check_token_local(record, token_problem)
        lock = self.check_catalog_lock()
        api_keys = ["token.server", "token.scope", "catalog.stack", "desktops.active", "batch.queues", "eks.access",
                    "catalog.readiness"]
        if not tls_ok:
            self.skip(api_keys, "needs a verified TLS connection to the EDH endpoint")
        elif record is None:
            self.skip(api_keys, "needs a token")
        elif self.check_token_server(record):
            self.check_scope()
            self.check_catalog()
            self.check_desktops()
            self.check_batch()
            self.check_eks()
            self.check_catalog_readiness(lock)
        self.check_availability()
        if aws:
            self.run_aws()
        else:
            self.check_release(None)
        if self.store is not None:
            self.warnings.extend(scrub(w) for w in getattr(self.store, "warnings", None) or [])
        return self.checks

    def _lookup_token(self):
        if self.store is None:
            return None, "no token store is available"
        try:
            return self.store.get(), None
        except Exception as exc:  # noqa: BLE001 - not logged in, wrong cluster or user, unsafe file mode
            return None, _short(exc)

    def _effective_settings(self, record):
        """Fill endpoint, pin, user and cluster id from the stored token, as the client does."""
        settings = self.settings
        if record is None or not dataclasses.is_dataclass(settings):
            return settings
        stored = str(getattr(self.store, "source", "") or "") not in ("env", "none", "")
        changes = {}
        if not settings.endpoint and stored and getattr(record, "endpoint", None):
            changes["endpoint"] = record.endpoint
        if not getattr(settings, "tls_pin_sha256", None) and stored and getattr(record, "tls_pin_sha256", None):
            changes["tls_pin_sha256"] = record.tls_pin_sha256
        if not settings.user and getattr(record, "user", None):
            changes["user"] = record.user
        if not settings.cluster_id:
            cluster_id = getattr(record, "cluster_id", None)
            if not cluster_id and hasattr(self.store, "cluster_id"):
                try:
                    cluster_id = self.store.cluster_id()
                except Exception:  # noqa: BLE001 - several state files: the config check reports it
                    cluster_id = None
            if cluster_id:
                changes["cluster_id"] = cluster_id
        return dataclasses.replace(settings, **changes) if changes else settings

    # -- configuration -------------------------------------------------------------------------------------
    def check_config(self) -> bool:
        s = self.settings
        endpoint = _field(s, "endpoint", default="")
        scheme, host, port = split_endpoint(endpoint)
        parts = urllib.parse.urlsplit(str(endpoint))
        if scheme != "https" or not host:
            self.add("cfg.endpoint", FAIL, f"No https:// EDH endpoint is configured (got {endpoint or 'nothing'!r}).",
                     REMEDIATION_CONFIG)
            ok = False
        elif parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
            self.add("cfg.endpoint", FAIL, "The EDH endpoint must be the portal origin only (no path, query or user "
                     "information).", REMEDIATION_CONFIG, endpoint=f"https://{host}:{port}")
            ok = False
        else:
            self.add("cfg.endpoint", PASS, f"Endpoint https://{host}:{port}")
            ok = True
        cluster_id = _field(s, "cluster_id", default="")
        if CLUSTER_ID_RE.match(str(cluster_id)):
            self.add("cfg.cluster", PASS, f"Cluster id {cluster_id}")
        else:
            self.add("cfg.cluster", FAIL, f"The cluster id must be 'edh-' plus 1 to 11 letters or digits (got "
                     f"{cluster_id or 'nothing'!r}).", REMEDIATION_CONFIG)
        user = _field(s, "user", default="")
        if not user:
            self.add("cfg.user", FAIL, "No EDH user name is configured or stored.", REMEDIATION_LOGIN)
        elif EDH_USER_RE.match(str(user)):
            self.add("cfg.user", PASS, f"User {user}")
        else:
            self.add("cfg.user", FAIL, f"{user!r} is not a valid EDH user name.", "Use your EDH directory user name.")
        try:
            from pai.edh import tls as edh_tls

            mode = edh_tls.describe(s)
            hint = edh_tls.verify_hint(s)
        except ImportError:
            mode, hint = "system trust store", ""
        if mode == "system trust store":
            self.add("cfg.tls", WARN, "Neither edh.tlsPinSha256 nor edh.caBundle is set, so only a certificate that "
                     "your system trust store accepts verifies. EDH's default certificate is self-signed.", hint)
        else:
            self.add("cfg.tls", PASS, f"TLS trust: {mode}")
        return ok

    def check_team(self) -> None:
        """The team's EDH settings that `pai edh init` writes, checked locally (``edh.team`` checks them against
        EDH's SSM record with --aws)."""
        s = self.settings
        version, vpc = _field(s, "edh_version"), _field(s, "vpc_id")
        subnets = [x for x in (_field(s, "desktop_subnets") or ()) if isinstance(x, dict)]
        region, acm = _field(s, "region"), _field(s, "tls_cert_acm_arn")
        self._team = bool(version or vpc or subnets or acm)
        if not self._team:
            self.add("cfg.team", SKIP, "`pai edh init` has not written the team's EDH settings (optional: a login "
                     "remembers the cluster, the portal and the pin).", REMEDIATION_INIT)
            return
        problems, notes = [], []
        if not region:
            notes.append("no AWS Region is set in edh.region, so AWS calls use the Region of your environment or "
                         "AWS profile")
        if vpc and not re.fullmatch(r"vpc-[0-9a-f]{8,17}", str(vpc)):
            problems.append(f"the VPC setting (edh.vpcId) {vpc!r} is not a VPC id")
        no_zone_id = [str(x.get("id")) for x in subnets if not x.get("az_id")]
        if no_zone_id:
            notes.append("desktop subnets without an AZ ID (zones are compared by AZ ID, because AZ names differ per "
                         "account): " + ", ".join(no_zone_id))
        reserved = _reserved(s) or {}
        ids = {str(x.get("id")) for x in subnets}
        if reserved.get("subnet_id") and ids and reserved["subnet_id"] not in ids:
            problems.append(f"the reserved subnet {reserved['subnet_id']} is not one of EDH's desktop subnets "
                            "(edh.desktopSubnets)")
        if acm and not _field(s, "tls_pin_sha256"):
            notes.append("the certificate ARN (edh.tlsCertAcmArn) is set without its pin (edh.tlsPinSha256)")
        if version and not SUPPORTED_RELEASE.match(str(version)):
            notes.append(f"the recorded EDH release (edh.version) is {version}; this integration is tested with EDH "
                         f"{TESTED_RELEASE}")
        zones = sorted({str(x.get("az_id") or x.get("az")) for x in subnets if x.get("az_id") or x.get("az")})
        details = {"version": version, "region": region, "vpc_id": vpc, "desktop_subnets": len(subnets) or None,
                   "zones": zones or None, "tls_cert_acm_arn": acm}
        if problems:
            self.add("cfg.team", FAIL, _sentence("; ".join(problems)), REMEDIATION_INIT, **details)
        elif notes:
            self.add("cfg.team", WARN, _sentence("; ".join(notes)),
                     REMEDIATION_INIT.replace("once per team", "again"), **details)
        else:
            text = f"Team settings from `pai edh init`: EDH {version or '(release not recorded)'}"
            if subnets:
                text += f", {len(subnets)} desktop subnet(s) in " + ", ".join(zones or ["unknown zones"])
            self.add("cfg.team", PASS, text + ".", **details)

    def check_availability(self) -> None:
        s = self.settings
        option = str(_field(s, "availability_default", default="workday"))
        window = _window(s)
        tz = _field(s, "schedule_timezone", default="UTC")
        problems, notes = [], []
        if option == "always":
            notes.append("the default availability is always on: new GPU desktops run around the clock and are "
                         "never stopped for idleness")
        elif option not in AVAILABILITY_OPTIONS:
            problems.append(f"availability default {option!r} is not one of {', '.join(AVAILABILITY_OPTIONS)}")
        if window is None or not (0 <= window[0] < window[1] <= 1440):
            problems.append("the workday window must start before it stops within one day (EDH has no overnight "
                            "windows)")
        reserved = _reserved(s)
        if option == "reserved" and not reserved:
            problems.append("the reserved option needs the edh.reserved block (capacity reservation id, subnet id, "
                            "instance type)")
        if reserved:
            missing = [k for k in ("capacity_reservation_id", "subnet_id", "instance_type") if not reserved.get(k)]
            if missing:
                problems.append("edh.reserved is missing " + ", ".join(missing))
            ends = parse_time(reserved.get("ends_at"))
            if reserved.get("ends_at") and ends is None:
                problems.append("edh.reserved.endsAt is not an ISO 8601 time")
            elif ends is not None and ends <= self.now:
                problems.append(f"the capacity reservation ended at {_iso(ends)}")
            elif ends is not None and ends - self.now < RESERVATION_WARN:
                notes.append(f"the capacity reservation ends in {_human_delta(ends - self.now)} ({_iso(ends)}); "
                             "reserved desktops lose their guaranteed capacity then")
        fallback = _as_list(_field(s, "fallback_instance_types"))
        shown = _format_window(window) if window and 0 <= window[0] < window[1] <= 1440 else None
        details = {"default": option, "window": shown, "timezone": tz, "fallback_instance_types": fallback or None}
        if problems:
            self.add("cfg.availability", FAIL, _sentence("; ".join(problems)),
                     "Fix the edh block in config.json (edh-on-aws/docs/reference/configuration.md"
                     "#desktop-availability-stacks-and-capacity-fallback).", **details)
        elif notes:
            fix = ("Use workday hold (the default) or on-demand: `pai config set edh.availabilityDefault workday`."
                   if option == "always" else
                   RESERVATION_END_FIX)
            self.add("cfg.availability", WARN, _sentence("; ".join(notes)), fix, **details)
        else:
            text = f"Default availability {option}"
            if option == "workday" and shown:
                text += f", Monday to Friday {shown} {tz}"
            self.add("cfg.availability", PASS, text + ".", **details)

    # -- network and TLS -----------------------------------------------------------------------------------
    def check_network(self) -> bool:
        _, host, port = split_endpoint(_field(self.settings, "endpoint"))
        try:
            addresses = self.probes.resolve(host, port)
        except Exception as exc:  # noqa: BLE001
            self.add("net.reach", FAIL, f"{host} does not resolve: {_short(exc)}",
                     "Check the endpoint, your DNS and your VPN.")
            return False
        private = bool(addresses) and all(_is_private(a) for a in addresses)
        try:
            self.probes.connect(host, port)
        except Exception as exc:  # noqa: BLE001
            if private:
                hint = ("The portal has private addresses only: connect through your VPN or private network, or "
                        "forward a local port with AWS Systems Manager Session Manager.")
            else:
                hint = ("Your network's public egress address must be on EDH's client allow-list (ask an EDH "
                        "administrator). If the account has VPC Block Public Access turned on, the portal subnets "
                        "need an exclusion: run `pai edh doctor --aws`.")
            self.add("net.reach", FAIL, f"TCP connection to {host}:{port} failed: {_short(exc)}", hint,
                     addresses=addresses)
            return False
        self.add("net.reach", PASS, f"{host}:{port} is reachable ({'private' if private else 'public'} address).",
                 addresses=addresses)
        return True

    def check_tls(self) -> bool:
        _, host, port = split_endpoint(_field(self.settings, "endpoint"))
        pin = str(_field(self.settings, "tls_pin_sha256", default="")).lower().replace(":", "")
        try:
            from pai.edh import tls as edh_tls

            hint = edh_tls.verify_hint(self.settings)
        except ImportError:
            hint = ""
        try:
            result = self.probes.tls(self.settings, host, port) or {}
        except Exception as exc:  # noqa: BLE001
            self.add("tls.verify", FAIL, f"TLS verification failed: {_short(exc)}", hint)
            return False
        fingerprint = str(result.get("sha256") or "").lower()
        if pin and fingerprint and fingerprint != pin:  # second layer behind the pinned context
            # Never shown: the presented certificate's fingerprint is what a man in the middle would offer; the pin
            # is read out of band (ACM), never from the connection.
            self.add("tls.verify", FAIL, "The server certificate does not match edh.tlsPinSha256; nothing was "
                     "sent.", hint)
            return False
        details = {"sha256": fingerprint or None, "protocol": result.get("protocol")}
        expiry = _parse_cert_time(result.get("not_after"))
        if expiry is not None:
            details["not_after"] = _iso(expiry)
            if expiry <= self.now:
                self.add("tls.verify", FAIL, f"The portal certificate expired at {_iso(expiry)}.",
                         "Ask an EDH administrator to renew the portal certificate.", **details)
                return False
            if expiry - self.now < CERT_WARN:
                self.add("tls.verify", WARN, f"Verified, but the portal certificate expires in "
                         f"{_human_delta(expiry - self.now)}.", "Ask an EDH administrator to renew the portal "
                         "certificate; a new certificate needs a new pin.", **details)
                return True
        how = "pinned certificate" if pin else "trusted certificate chain"
        self.add("tls.verify", PASS, f"TLS verified ({how}).", **details)
        return True

    # -- token ---------------------------------------------------------------------------------------------
    def check_token_local(self, record, problem):
        if record is None:
            message = f"No usable EDH token: {problem}" if problem else "No EDH token found."
            self.add("token.local", FAIL, message, REMEDIATION_LOGIN)
            return None
        source = str(getattr(self.store, "source", "") or "unknown")
        details = {"source": source, "token_id": getattr(record, "token_id", None),
                   "hint": getattr(record, "hint", None)}
        if source == "file":
            path = None
            try:
                path = self.store.state_path() if hasattr(self.store, "state_path") else None
            except Exception:  # noqa: BLE001
                path = None
            if path is not None:
                details["path"] = str(path)
                mode = _file_mode(path)
                if mode is not None and mode & 0o077:
                    self.add("token.local", FAIL, f"The token file is readable by other users (mode {mode:o}).",
                             f"Run `chmod 600 '{path}'`.", **details)
                    return record
        expires = parse_time(getattr(record, "expires_at", None))
        if expires is not None and expires <= self.now:
            self.add("token.local", FAIL, f"The stored token expired at {_iso(expires)}.", REMEDIATION_LOGIN,
                     **details)
            return record
        self.add("token.local", PASS, f"Token found ({source}).", **details)
        return record

    def check_token_server(self, record) -> bool:
        tokens, err = self._get("/api/user/tokens")
        if err is not None:
            status = getattr(err, "status", None)
            if _is_feature_denied(err):
                self.add("token.server", FAIL, "API tokens are turned off for you on this cluster.",
                         "Ask an EDH administrator to enable My API Tokens for you.")
            elif status in (401, 403):
                self.add("token.server", FAIL, "EDH refused the token: it is invalid, expired or revoked, or it "
                         "may not list tokens.", REMEDIATION_LOGIN, http_status=status)
            else:
                self.add("token.server", FAIL, f"Listing your tokens failed: {_short(err)}", REMEDIATION_RETRY,
                         http_status=status)
            self.skip(["token.scope", "catalog.stack", "desktops.active", "batch.queues"], "needs a working token")
            return False
        tokens = [t for t in tokens if isinstance(t, dict)] if isinstance(tokens, list) else []
        token_id = getattr(record, "token_id", None)
        mine = next((t for t in tokens if token_id is not None and str(t.get("id")) == str(token_id)), None)
        if mine is None:
            hint = getattr(record, "hint", None) or ""
            mine = next((t for t in tokens if hint and t.get("hint") == hint), None)
        if mine is None:
            self.add("token.server", FAIL, "Your token is not among your active EDH tokens (revoked or expired).",
                     REMEDIATION_LOGIN)
            self.skip(["token.scope"], "the token's scope is unknown")
            return True  # the token still authenticated the list call, so the read checks can run
        self._permissions = mine.get("permissions") if isinstance(mine.get("permissions"), dict) else {}
        details = {k: mine.get(k) for k in ("id", "name", "hint", "expires_at", "renewable", "renewal_count",
                                             "max_renewals", "created_at", "last_used_at")}
        expires = parse_time(mine.get("expires_at"))
        renewable = bool(mine.get("renewable"))
        cap = mine.get("max_renewals")
        exhausted = cap is not None and int(mine.get("renewal_count") or 0) >= int(cap)
        from_env = str(getattr(self.store, "source", "")) == "env"
        if expires is None:
            self.add("token.server", WARN, "Your token never expires.",
                     "Run `pai edh logout` and `pai edh login`: the CLI asks for an expiring, renewable token.",
                     **details)
        elif expires <= self.now:
            self.add("token.server", FAIL, f"Your token expired at {_iso(expires)}.", REMEDIATION_LOGIN, **details)
        elif expires - self.now < RENEW_WINDOW and (not renewable or exhausted or from_env):
            why = "comes from PAI_EDH_TOKEN, which the CLI never renews" if from_env else "cannot be renewed"
            self.add("token.server", WARN, f"Your token expires in {_human_delta(expires - self.now)} and {why}.",
                     f"Replace it before {_iso(expires)}: run `pai edh login`, or ask its issuer for a new one.",
                     **details)
        elif expires - self.now < RENEW_WINDOW:
            from pai.edh.credentials import renew_threshold

            threshold = renew_threshold(getattr(record, "renewal_hours", None))
            when = ("the next `pai edh` command renews it" if expires - self.now < threshold else
                    f"pai renews it once less than {_human_delta(threshold)} remain")
            self.add("token.server", PASS, f"Token valid for {_human_delta(expires - self.now)}; {when}.", **details)
        else:
            self.add("token.server", PASS, f"Token valid for {_human_delta(expires - self.now)} "
                     f"({'renewable' if renewable else 'not renewable'}).", **details)
        return True

    def check_scope(self) -> None:
        if self._permissions is None:
            return
        table = command_scopes()
        uncovered = {}
        for command, endpoints in table.items():
            missing = [f"{m} {p}" for m, p in endpoints if not scope_allows(self._permissions, m, p)]
            if missing:
                uncovered[command] = missing
        # The front doors count only where the team uses them: Batch with edh.batch or a token with any Batch path,
        # EKS with edh.eks or a token with any EKS path. Missing paths of an unused front door are left out.
        wanted = {family: _field(self.settings, family) is not None or any(
            scope_allows(self._permissions, m, p) for eps in table.values() for m, p in eps if _front_door(p) == family)
            for family in ("batch", "eks")}
        relevant = {}
        for command, missing in uncovered.items():
            kept = [item for item in missing if wanted.get(_front_door(item.split(" ", 1)[-1]), True)]
            if kept:
                relevant[command] = kept
        core_missing = [c for c in CORE_COMMANDS if c in uncovered]
        covered = len(table) - len(uncovered)
        details = {"covered": covered, "total": len(table), "uncovered": uncovered or None}
        document = scope_document()
        stale = []
        if document:
            for path, methods in (document.get("allow") or {}).items():
                for method in methods or []:
                    concrete = str(path).replace("*", "1")
                    if method != "*" and not scope_allows(self._permissions, str(method), concrete):
                        stale.append(f"{method} {path}")
            details["missing_from_scope_document"] = stale or None
        summary = "; ".join(f"{c} ({', '.join(m)})" for c, m in sorted(relevant.items()))
        ldap_note = ""
        if any("GET /api/ldap/user" in m for m in relevant.values()):
            ldap_note = (" EDH's stack lookup calls GET /api/ldap/user with your token, so without it the stack, "
                         "profile and project are checked only by EDH when you create a desktop.")
        if core_missing:
            self.add("token.scope", FAIL, f"Your token cannot run {', '.join(core_missing)}. Not covered: {summary}.",
                     REMEDIATION_SCOPE, **details)
        elif relevant:
            self.add("token.scope", WARN, f"{covered} of {len(table)} commands are covered. Not covered: "
                     f"{summary}.{ldap_note}", REMEDIATION_SCOPE, **details)
        elif stale:
            self.add("token.scope", WARN, "Your token covers every command, but predates the current scope "
                     "document (missing: " + ", ".join(stale) + ").", REMEDIATION_SCOPE, **details)
        else:
            note = "" if not uncovered else "; the Batch commands are not in its scope"
            self.add("token.scope", PASS, f"Your token covers {covered} of {len(table)} commands{note}.", **details)
        self._check_breadth()

    def _check_breadth(self) -> None:
        allow = self._permissions.get("allow") or {}
        broad = sorted(p for p in allow if str(p).endswith("*") and p not in EXPECTED_WILDCARDS)
        admin = sorted(p for p in allow if str(p).startswith("/api/admin")
                       and scope_allows(self._permissions, "GET", str(p).replace("*", "1")))
        findings = []
        if broad:
            findings.append("wildcard paths " + ", ".join(broad))
        if admin:
            findings.append("admin paths " + ", ".join(admin))
        if scope_allows(self._permissions, "POST", "/api/user/tokens"):
            findings.append("POST /api/user/tokens (it can create further tokens)")
        if findings:
            self.add("token.breadth", WARN, "Your token allows more than the CLI needs: " + "; ".join(findings) + ".",
                     "Use a token with the CLI's scope document (exact paths only): run `pai edh login` again.")
        else:
            self.add("token.breadth", PASS, "The token allows exact paths only, and no admin path.")

    # -- catalog -------------------------------------------------------------------------------------------
    @staticmethod
    def _stack_view(stack: dict) -> dict:
        """The fields of EDH's per-user stack record that `pai edh desktop create` classifies stacks by."""
        return {"name": stack.get("stack_name"), "share_scope": stack.get("share_scope"),
                "base_os": stack.get("ami_base_os"), "arch": stack.get("ami_arch"),
                "created_by": stack.get("created_by")}

    def _is_pai_gpu(self, stack: dict) -> bool:
        """A PAI GPU stack as `pai edh desktop create` sees it (pai-*, Ubuntu 24.04 x86_64, offered to users)."""
        from pai.edh.cmd_desktop import is_pai_gpu_stack

        return is_pai_gpu_stack(self._stack_view(stack)) and "bake" not in str(stack.get("stack_name"))

    def _is_edh_ubuntu(self, stack: dict) -> bool:
        """EDH's own default Ubuntu 24.04 x86_64 stack, the self-service default without a PAI GPU stack."""
        from pai.edh.cmd_desktop import is_edh_ubuntu_stack

        return is_edh_ubuntu_stack(self._stack_view(stack))

    def _fits(self, stack: dict) -> bool:
        """True when the stack takes the configured instance type and project, as `desktop create` checks."""
        allowed = _allowed_types(stack.get("profile") or {}, stack.get("ami_arch"))
        configured, project = _field(self.settings, "instance_type"), _field(self.settings, "project")
        projects = [str(p) for p in (stack.get("allowed_projects") or [])]
        return ((not configured or not allowed or configured in allowed)
                and (not project or not projects or project in projects))

    def check_catalog(self) -> None:
        dependents = ["catalog.gpu-stack", "catalog.profile", "catalog.gpu-profile", "catalog.project",
                      "budget.desktop"]
        if not self._allows("GET", "/api/user/resources_permissions"):
            self.add("catalog.stack", SKIP, "Your token cannot list desktop stacks.", REMEDIATION_SCOPE)
            self.skip(dependents, "needs the desktop stack list")
            return
        message, err = self._get("/api/user/resources_permissions",
                                 {"virtual_desktops": "all", "exclude_columns": "thumbnail"})
        if err is not None:
            text = _short(err)
            if _LDAP_SCOPE_HINT in text.lower() and "not authorized" in text.lower():
                self.add("catalog.stack", FAIL, "EDH could not list your desktop stacks: its stack lookup also calls "
                         "GET /api/ldap/user with your token, and your token's scope does not allow that path.",
                         REMEDIATION_SCOPE)
            else:
                self.add("catalog.stack", FAIL, f"Listing your desktop stacks failed: {text}", REMEDIATION_RETRY)
            self.skip(dependents, "needs the desktop stack list")
            return
        stacks = message.get("software_stacks") if isinstance(message, dict) else None
        stacks = [s for s in (stacks or []) if isinstance(s, dict) and s.get("is_active") is not False]
        names = sorted(str(s.get("stack_name")) for s in stacks)
        pai = [s for s in stacks if self._is_pai_gpu(s)]
        edh_ubuntu = [s for s in stacks if self._is_edh_ubuntu(s)]
        self._check_gpu_stack(stacks, pai, edh_ubuntu)
        dependents = dependents[1:]
        wanted = _field(self.settings, "software_stack_id")
        crowded = []
        if wanted not in (None, ""):
            chosen = [s for s in stacks if str(s.get("id")) == str(wanted) or s.get("stack_name") == str(wanted)]
            if not chosen:
                self.add("catalog.stack", FAIL, f"Software stack {wanted} is not visible to you.",
                         "Ask an EDH administrator to attach the stack to your project (one-time setup steps OP-C4.1 "
                         "and OP-C4.3), or correct edh.softwareStackId.", visible=names)
                self.skip(dependents, "needs the stack that desktops use")
                return
            how = "edh.softwareStackId"
        else:
            # The stack `pai edh desktop create` takes without --stack: a PAI GPU stack that fits the configured
            # instance type and project, else EDH's default Ubuntu 24.04 x86_64 stack (users self-serve on it).
            fitting = [s for s in pai if self._fits(s)]
            crowded = fitting if len(fitting) > 1 else []
            chosen = fitting or pai or [s for s in edh_ubuntu if self._fits(s)] or edh_ubuntu
            if not chosen:
                visible = f" (visible to you: {', '.join(names)})" if names else ""
                self.add("catalog.stack", FAIL, "Neither a PAI GPU stack nor EDH's default Ubuntu 24.04 (x86_64) stack "
                         f"is visible to you{visible}.", REMEDIATION_STACK, visible=names)
                self.skip(dependents, "needs the stack that desktops use")
                return
            how = "a PAI GPU stack" if chosen[0] in pai else "EDH's default Ubuntu 24.04 stack, self-service"
        stack = chosen[0]
        share_scope = stack.get("share_scope") or "cluster"
        default = self._is_edh_ubuntu(stack)
        details = {"id": stack.get("id"), "name": stack.get("stack_name"), "base_os": stack.get("ami_base_os"),
                   "arch": stack.get("ami_arch"), "root_size_gb": stack.get("ami_root_disk_size"),
                   "share_scope": share_scope, "chosen_as": how, "edh_default": default or None,
                   "candidates": [s.get("stack_name") for s in chosen] if len(chosen) > 1 else None}
        label = f"Stack {stack.get('stack_name')} (id {stack.get('id')}; {how})"
        if crowded:
            self.add("catalog.stack", WARN, f"{len(crowded)} PAI GPU stacks fit "
                     f"{_field(self.settings, 'instance_type') or 'the desktop'}: "
                     + ", ".join(f"{s.get('stack_name')} (id {s.get('id')})" for s in crowded)
                     + "; `pai edh desktop create` asks for --stack.",
                     "Set the team's default once: `pai config set edh.softwareStackId <id>`.", **details)
        elif share_scope == "cluster" and not default:
            self.add("catalog.stack", WARN, f"{label} lets desktops be shared with anyone in the cluster.",
                     "PAI stacks use share scope 'project': an EDH admin recreates the stack with "
                     "`pai edh admin stack create` (the share scope is fixed when a stack is created).", **details)
        else:
            note = "; its desktops can be shared with anyone in the cluster" if default and share_scope == "cluster" \
                else ""
            self.add("catalog.stack", PASS, f"{label} is visible{note}.", **details)
        self._check_profile(stack, edh_default=default)
        self._check_gpu_profile(stack, pai_stack=stack in pai)
        project = self._check_project(stack)
        if project is None and _field(self.settings, "project"):
            self.add("budget.desktop", SKIP, "Needs a project that offers the stack (see catalog.project).")
        else:
            self._check_budget(project)

    def _check_gpu_stack(self, stacks, pai, edh_ubuntu) -> None:
        """Whether a PAI GPU stack is offered (optional: users self-serve on EDH's default Ubuntu 24.04 stack)."""
        others = sorted(str(s.get("stack_name")) for s in stacks
                        if str(s.get("stack_name", "")).startswith("pai-") and s not in pai
                        and not any(w in str(s.get("stack_name")) for w in ("bake", "candidate"))
                        and s.get("share_scope") != "none")
        labels = [f"{s.get('stack_name')} (id {s.get('id')})" for s in pai]
        details = {"pai_gpu_stacks": labels or None, "not_ubuntu2404_x86_64": others or None,
                   "edh_default_ubuntu2404": bool(edh_ubuntu)}
        if others:
            self.add("catalog.gpu-stack", WARN, "These pai- stacks are not Ubuntu 24.04 x86_64, so `pai edh desktop "
                     "create` never picks them by default: " + ", ".join(others) + ".",
                     "PAI GPU stacks are Ubuntu 24.04 x86_64: an EDH admin creates one with `pai edh admin stack "
                     "create --from-image latest` (or `--from-base ubuntu2404`).", **details)
        elif labels:
            self.add("catalog.gpu-stack", PASS, "PAI GPU stack(s) visible to you: " + ", ".join(labels) + ".",
                     **details)
        else:
            fallback = ("desktops use EDH's default Ubuntu 24.04 (x86_64) stack" if edh_ubuntu else
                        "and EDH's default Ubuntu 24.04 (x86_64) stack is not visible either")
            self.add("catalog.gpu-stack", SKIP, f"No PAI GPU stack is visible to you (optional): {fallback}. An EDH "
                     "admin can add one with `pai edh admin stack create`.", **details)

    def _gpu_counts(self, types) -> dict:
        """GPUs per instance type: EDH's instance type specs, else AWS's published sizes of the PAI families."""
        specs = self._gpu_specs(sorted(types))
        counts = {}
        for itype in types:
            spec = specs.get(itype) if isinstance(specs, dict) else None
            if isinstance(spec, dict) and isinstance(spec.get("gpu"), int):
                counts[itype] = spec["gpu"]
            else:
                family, _, size = str(itype).partition(".")
                if size in PUBLISHED_GPUS.get(family, {}):
                    counts[itype] = PUBLISHED_GPUS[family][size]
        return counts

    def _check_gpu_profile(self, stack: dict, pai_stack: bool) -> None:
        """The GPU sizes of the stack's profile: the single-GPU sizes of g6e and g7 (the PAI default), multi-GPU
        sizes only on purpose. For a PAI GPU stack this is the PAI GPU profile (pai-gpu)."""
        profile = stack.get("profile") or {}
        name = profile.get("profile_name")
        allowed = _allowed_types(profile, stack.get("ami_arch"))
        family_types = [t for t in allowed if t.split(".")[0] in GPU_FAMILIES]
        counts = self._gpu_counts(family_types)
        single = {f: sorted((t for t in family_types if t.split(".")[0] == f and counts.get(t) == 1), key=_size_key)
                  for f in GPU_FAMILIES}
        multi = sorted((t for t in family_types if (counts.get(t) or 0) > 1), key=_size_key)
        missing = [f for f in GPU_FAMILIES if not single[f]]
        details = {"profile": name, "pai_gpu_profile": name == PAI_GPU_PROFILE, "single_gpu": single,
                   "multi_gpu": multi or None}
        sizes = "; ".join(f"{f}: {', '.join(single[f])}" for f in GPU_FAMILIES if single[f])
        if missing:
            which = " and ".join(missing)
            if pai_stack:
                fix = (f"An EDH admin runs `pai edh admin stack create` again: profile {PAI_GPU_PROFILE} then offers "
                       "the single-GPU sizes of g6e and g7 (`--families` limits them on purpose).")
            else:
                fix = ("Choose an instance type that the profile allows (edh.instanceType); EDH offers a family only "
                       "where the Region has it. A team with an EDH admin can add a PAI GPU stack with `pai edh admin "
                       "stack create`.")
            self.add("catalog.gpu-profile", WARN, f"Profile {name} offers no single-GPU {which} size"
                     + (f" ({sizes})." if sizes else "."), fix, **details)
        else:
            self.add("catalog.gpu-profile", PASS, f"Profile {name} offers the single-GPU sizes {sizes}"
                     + (f"; multi-GPU sizes too: {', '.join(multi)}" if multi else "") + ".", **details)

    def _check_profile(self, stack: dict, edh_default: bool = False) -> None:
        profile = stack.get("profile") or {}
        allowed = _allowed_types(profile, stack.get("ami_arch"))
        s = self.settings
        configured = _field(s, "instance_type")
        fallback = _as_list(_field(s, "fallback_instance_types"))
        reserved = _reserved(s) or {}
        problems, notes = [], []
        if configured and configured not in allowed:
            problems.append(f"instance type {configured} (edh.instanceType) is not in profile "
                            f"{profile.get('profile_name')}")
        if reserved.get("instance_type") and reserved["instance_type"] not in allowed:
            problems.append(f"the reserved instance type {reserved['instance_type']} is not in the profile")
        subnets = _as_list(profile.get("allowed_subnet_ids"))
        if reserved.get("subnet_id") and subnets and reserved["subnet_id"] not in subnets:
            problems.append(f"the reserved subnet {reserved['subnet_id']} is not one of the profile's subnets")
        skipped = [t for t in fallback if t not in allowed]
        if skipped:
            notes.append("the capacity fallback skips " + ", ".join(skipped) + " (not in the profile)")
        max_root, root = profile.get("max_root_size"), stack.get("ami_root_disk_size")
        if isinstance(max_root, int) and isinstance(root, int) and root > max_root:
            problems.append(f"the stack's root size of {root} GB exceeds the profile's maximum of {max_root} GB")
        wanted = [t for t in [configured, *fallback] if t]
        wanted += [t for t in allowed if t.split(".")[0] in GPU_FAMILIES and t not in wanted]
        wanted += [t for t in allowed if t not in wanted]
        specs = self._gpu_specs(wanted)
        multi = sorted(t for t in allowed if isinstance(specs.get(t), dict) and isinstance(specs[t].get("gpu"), int)
                       and specs[t]["gpu"] > 1)
        no_gpu = sorted(t for t in [configured, *fallback] if t and isinstance(specs.get(t), dict)
                        and not specs[t].get("gpu"))
        multi_configured = [t for t in [configured, *fallback] if t in multi]
        if multi_configured:
            problems.append("configured instance types with more than one GPU: " + ", ".join(multi_configured)
                            + " (PAI desktops use one GPU, and EDH never stops multi-GPU desktops for idleness)")
        elif multi and not edh_default:  # EDH's own default profile allows whole families; users pick the size
            notes.append("the profile allows multi-GPU sizes " + ", ".join(multi) + ", which EDH never stops for "
                         "idleness")
        if no_gpu:
            problems.append("configured instance types without a GPU: " + ", ".join(no_gpu))
        details = {"profile": profile.get("profile_name"), "allowed_instance_types": allowed,
                   "max_root_size_gb": max_root}
        if problems:
            self.add("catalog.profile", FAIL, _sentence("; ".join(problems)),
                     "Use an instance type that the profile allows (edh.instanceType), or ask an EDH administrator "
                     "to extend the profile of your stack.", **details)
        elif notes:
            self.add("catalog.profile", WARN, _sentence("; ".join(notes)),
                     "Keep edh.fallbackInstanceTypes inside the profile; multi-GPU sizes belong in a separate "
                     "profile.", **details)
        else:
            shown = ", ".join(allowed) if len(allowed) <= 12 else (
                f"{len(allowed)} instance types" + (f", {configured} among them" if configured else ""))
            self.add("catalog.profile", PASS, f"Profile {profile.get('profile_name')} allows "
                     f"{shown or 'no instance types'}.", **details)

    def _gpu_specs(self, types: list[str]) -> dict:
        if not types or not self._allows(*_SPECS):
            return {}
        message, err = self._get(_SPECS[1], {"instance_types": ",".join(list(types)[:40])})
        return message if err is None and isinstance(message, dict) else {}

    def _check_project(self, stack: dict):
        configured = _field(self.settings, "project")
        projects = [str(p) for p in (stack.get("allowed_projects") or [])]
        budgets = [b for b in (stack.get("allowed_aws_budgets") or []) if b]
        if configured and configured not in projects:
            self.add("catalog.project", FAIL, f"Project {configured} does not offer stack {stack.get('stack_name')} "
                     f"to you (your projects for it: {', '.join(projects) or 'none'}).",
                     "Ask an EDH administrator to add the stack and you to the project (one-time setup step "
                     "OP-C4.1), or correct edh.project (`pai edh init --project <project>`).", projects=projects)
            return None
        project = configured or (projects[0] if len(projects) == 1 else None)
        if not budgets:
            self.add("catalog.project", WARN, "No AWS budget is linked to the stack's projects, so EDH never refuses "
                     "new desktops when the spend limit is reached.", "Ask an EDH administrator to link the PAI "
                     "desktop budget to the project (one-time setup step OP-C4.1).", project=project,
                     projects=projects)
        else:
            self.add("catalog.project", PASS, f"Project {project or ', '.join(projects)}, with a linked budget.",
                     project=project, projects=projects)
        return project

    def _check_budget(self, project) -> None:
        if not project:
            self.add("budget.desktop", SKIP, "No single project to check; set edh.project.")
            return
        if not self._allows("GET", "/api/cost_management/budget"):
            self.add("budget.desktop", SKIP, "Your token cannot read budgets.", REMEDIATION_SCOPE)
            return
        message, err = self._get("/api/cost_management/budget", {"project_name": project})
        if err is not None:
            self.add("budget.desktop", FAIL, f"The budget lookup for project {project} failed: {_short(err)}",
                     "Check edh.project; ask an EDH administrator whether the project and its budget exist.")
            return
        message = message if isinstance(message, dict) else {}
        if not message.get("budget_exist"):
            self.add("budget.desktop", WARN, f"Project {project} has no AWS budget.",
                     "Ask an EDH administrator to link the PAI desktop budget to the project (one-time setup "
                     "step OP-C4.1).")
            return
        usage = float(message.get("usage_pct") or 0)
        details = {"usage_pct": usage, "forecast_pct": message.get("forecast_pct")}
        if usage >= 100:
            self.add("budget.desktop", FAIL, f"The desktop budget is used up ({usage:.0f} %): EDH refuses new desktops.",
                     "Ask your team lead to raise the budget, or delete desktops you no longer need.", **details)
        elif usage >= 80:
            self.add("budget.desktop", WARN, f"The desktop budget is {usage:.0f} % used.",
                     "Stop desktops you are not using; EDH refuses new desktops at 100 %.", **details)
        else:
            self.add("budget.desktop", PASS, f"The desktop budget is {usage:.0f} % used.", **details)

    # -- desktops ------------------------------------------------------------------------------------------
    def check_desktops(self) -> None:
        if not self._allows(*_LIST):
            self.add("desktops.active", SKIP, "Your token cannot list desktops.", REMEDIATION_SCOPE)
            return
        message, err = self._get(_LIST[1], {"is_active": "true"})
        if err is not None:
            self.add("desktops.active", FAIL, f"Listing your desktops failed: {_short(err)}", REMEDIATION_RETRY)
            return
        sessions = list(message.values()) if isinstance(message, dict) else (message or [])
        rows = []
        for item in sessions:
            if not isinstance(item, dict):
                continue
            # Allow-list projection: connection strings, broker tokens and passwords are never copied.
            rows.append({"name": item.get("session_name"), "uuid": item.get("session_uuid"),
                         "state": item.get("session_state"), "instance_type": item.get("instance_type"),
                         "os_family": item.get("os_family"),
                         "availability": classify_schedule(item.get("schedule"))})
        linux = [r for r in rows if str(r.get("os_family") or "linux").lower() != "windows"]
        always = sorted(str(r["name"]) for r in rows if r["availability"] == "always")
        counts = {}
        for row in rows:
            counts[row["availability"]] = counts.get(row["availability"], 0) + 1
        notes = []
        if len(linux) >= DESKTOP_LIMIT:
            notes.append(f"you have {len(linux)} Linux desktops, EDH's limit per user")
        if always:
            notes.append("these desktops run around the clock and are never stopped for idleness: " + ", ".join(always))
        if notes:
            self.add("desktops.active", WARN, _sentence("; ".join(notes)),
                     "Delete desktops you no longer need (`pai edh desktop delete`); use workday hold or on-demand "
                     "(`pai edh desktop schedule`).", desktops=rows, availability=counts)
        else:
            summary = " (" + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + ")" if counts else ""
            self.add("desktops.active", PASS, f"{len(rows)} active desktop(s){summary}.", desktops=rows or None)

    # -- Batch front door ----------------------------------------------------------------------------------
    def _batch_list(self, kind: str):
        path = f"{_BATCH}/{kind}"
        if not self._allows("GET", path):
            return None, None
        message, err = self._get(path, {"status": "ACTIVE"} if kind == "job_definition" else None)
        if err is None:
            message = [m for m in message if isinstance(m, dict)] if isinstance(message, list) else []
            self._note_release(message)
        return message, err

    def _note_release(self, resources) -> None:
        cluster_id = _field(self.settings, "cluster_id")
        for resource in resources:
            tags = resource.get("tags") or {}
            if tags.get("edh:ClusterId") == cluster_id and tags.get("edh:Version") and not self._api_release:
                self._api_release = str(tags["edh:Version"])

    def check_batch(self) -> None:
        batch = _field(self.settings, "batch")
        configured = isinstance(batch, dict)
        batch = batch if configured else {}
        prefix = str(_field(batch, "name_prefix", default=DEFAULT_BATCH_PREFIX))
        default_queue = _field(batch, "default_queue")
        cluster_id = _field(self.settings, "cluster_id")
        queues, err = self._batch_list("job_queue")
        definitions, def_err = self._batch_list("job_definition")
        if queues is None and err is None:
            if configured:
                self.add("batch.queues", FAIL, "Your token cannot list Batch queues.", REMEDIATION_SCOPE)
            else:
                self.add("batch.queues", SKIP, "The Batch front door is not configured, and your token has no Batch "
                         "scope.")
            return
        if err is not None:
            denied = _is_feature_denied(err)
            if denied:
                text = "EDH's Batch pages and API are not enabled for you."
                fix = "Ask an EDH administrator to add you to the Batch allow-list (one-time setup step OP-C5)."
            else:
                text, fix = f"Listing Batch queues failed: {_short(err)}", REMEDIATION_RETRY
            if not configured:
                text = "The Batch front door is not configured (edh.batch). " + text
            self.add("batch.queues", FAIL if configured else SKIP, text, fix if configured else "")
            return
        ours = [q for q in queues if str(q.get("jobQueueName", "")).startswith(prefix)
                and (q.get("tags") or {}).get("edh:ClusterId") != cluster_id]
        usable = sorted(str(q.get("jobQueueName")) for q in ours
                        if q.get("state") == "ENABLED" and q.get("status") == "VALID")
        visible = sorted(str(q.get("jobQueueName")) for q in queues)
        if default_queue and default_queue not in usable:
            self.add("batch.queues", FAIL, f"edh.batch.defaultQueue {default_queue} is not visible to you in EDH (or "
                     "not VALID and ENABLED).", "The PAI admin enables the front door in edh-on-aws/infra "
                     "(enable_batch_front_door); an EDH administrator attaches the submit policy (one-time setup step "
                     "OP-I2).",
                     visible=visible)
        elif not usable and configured:
            self.add("batch.queues", FAIL, f"No PAI job queue ({prefix}*) is visible to you in EDH.",
                     "The PAI admin enables the front door in edh-on-aws/infra (enable_batch_front_door), which tags "
                     "the queues with edh:visibility:<cluster_id>=true.", visible=visible)
        elif not usable:
            self.add("batch.queues", SKIP, f"The Batch front door is not set up: no PAI job queue ({prefix}*) is "
                     "visible.", visible=visible)
            return
        else:
            self.add("batch.queues", PASS, "Visible PAI job queues: " + ", ".join(usable) + ".", visible=visible)
        self._check_definitions(definitions, def_err, prefix, cluster_id)

    # -- EKS front doors -----------------------------------------------------------------------------------
    def check_eks(self) -> None:
        """The EKS front door's token-only checks (eks.namespace, eks.user-label, eks.access, eks.clusters,
        eks.version, eks.reach); see pai.edh.eks_backend.doctor_findings."""
        try:
            from pai.edh import eks_backend  # lazy: keeps the doctor's import light
        except ImportError:  # pragma: no cover - ships with pai
            return
        for found in eks_backend.doctor_findings(self._get, self.settings, user=_field(self.settings, "user"),
                                                 allows=self._allows):
            self.add(found["key"], found["status"], found["message"], found.get("remediation", ""),
                     **(found.get("details") or {}))

    # -- training-job catalog -------------------------------------------------------------------------------
    def check_catalog_lock(self):
        """catalog.lock (the lock parses, its digests hold, it needs no newer CLI) and catalog.compile (the
        committed lock matches its sources, where the sources and PyYAML are here). Returns the lock or None."""
        try:
            from pai.edh import catalog as job_catalog
        except ImportError:  # pragma: no cover - ships with pai
            self.add("catalog.lock", SKIP, "The job catalog is not part of this pai installation.")
            return None
        try:
            from pai.edh import cmd_run  # the lock the run commands read (edh.catalog.lock, else the built-in one)

            lock = job_catalog.load_lock(cmd_run.lock_path(self.settings))
        except job_catalog.CatalogError as exc:
            self.add("catalog.lock", FAIL, f"The job catalog lock cannot be used: {_short(exc.message)}",
                     exc.hint or "Run `pai edh catalog compile` in the checkout, or fix edh.catalog.lock.")
            self.skip(["catalog.compile"], "needs a readable lock")
            return None
        except Exception as exc:  # noqa: BLE001 - outside a checkout, an unreadable path
            self.add("catalog.lock", SKIP, f"No job catalog lock here: {_short(getattr(exc, 'message', None) or exc)}")
            self.skip(["catalog.compile"], "needs a readable lock")
            return None
        path = getattr(lock, "path", None)
        entries = getattr(lock, "entries", None) or {}
        self.add("catalog.lock", PASS, f"Job catalog lock {path}: {len(entries)} entries, digest "
                 f"{str(getattr(lock, 'catalog_digest', '') or '')[:19]}.", path=str(path) if path else None)
        self._check_catalog_compile(path)
        return lock

    def _check_catalog_compile(self, path) -> None:
        import importlib.util

        if importlib.util.find_spec("yaml") is None:  # compiling needs PyYAML; running the catalog does not
            self.add("catalog.compile", SKIP, "PyYAML is not installed, so the sources are not compiled here.")
            return
        from pai.edh.catalog import compiler, sources
        root = sources.repo_root()
        builtin = sources.builtin_dir(root) if root is not None else None
        default = builtin / "catalog.lock.json" if builtin is not None else None
        if path is None or default is None or Path(path).resolve() != default.resolve():
            self.add("catalog.compile", SKIP, "The lock is a team lock outside the built-in catalog; check it with "
                     "`pai edh catalog compile --overlay <dir> --check` in the team's repository.")
            return
        try:
            result = compiler.compile_catalog(root=root, previous=compiler.read_previous(default))
        except Exception as exc:  # noqa: BLE001 - a broken source is a finding, not a crash
            self.add("catalog.compile", WARN, f"The catalog sources could not be compiled: {_short(exc)}",
                     "Run `pai edh catalog validate` for the findings.")
            return
        errors = [f for f in result.findings if getattr(f, "severity", "error") == "error"]
        if result.lock is None or errors:
            self.add("catalog.compile", WARN, f"The catalog sources have {len(errors)} problem(s).",
                     "Run `pai edh catalog validate`.")
        elif not compiler.is_current(result.lock, default):
            self.add("catalog.compile", WARN, "The committed lock does not match its sources.",
                     "Run `pai edh catalog compile` and commit edh-on-aws/catalog/catalog.lock.json.")
        else:
            self.add("catalog.compile", PASS, "The committed lock matches the catalog sources.")

    def check_catalog_readiness(self, lock) -> None:
        """catalog.readiness, catalog.drift and catalog.contract: the readiness table of `pai edh catalog`, through
        its own code path (pai.edh.cmd_run.discover), with the token only."""
        keys = ["catalog.readiness", "catalog.drift", "catalog.contract"]
        if lock is None:
            self.skip(keys, "needs the job catalog lock")
            return
        try:
            from pai.edh import cmd_run
        except ImportError:  # pragma: no cover - ships with pai
            self.skip(keys, "the catalog commands are not installed")
            return
        if not (self._allows("GET", f"{_BATCH}/job_definition") and self._allows("GET", f"{_BATCH}/job_queue")):
            self.add("catalog.readiness", WARN, "Your token cannot list Batch job definitions and queues, so the "
                     "catalog's readiness is unknown.", REMEDIATION_SCOPE)
            self.skip(keys[1:], "needs the readiness")
            return
        try:
            catalog = cmd_run.load_catalog({}, self.settings)
            states = cmd_run.discover(None, self.settings, self.client, catalog, None, fresh=True, write=False)
        except Exception as exc:  # noqa: BLE001 - every failure becomes a check result
            self.add("catalog.readiness", WARN, f"The catalog's readiness could not be read: {_short(exc)}",
                     REMEDIATION_RETRY)
            self.skip(keys[1:], "needs the readiness")
            return
        catalog_block = _field(self.settings, "catalog") or {}
        required = [str(r) for r in (catalog_block.get("required") or []) if isinstance(r, str)] \
            if isinstance(catalog_block, dict) else []
        rows, ready, drift, legacy, missing = {}, [], [], [], []
        for entry_id, backends in sorted(states.items()):
            row = {name: state.state for name, state in sorted(backends.items()) if state.state != "not-declared"}
            rows[entry_id] = row
            if any(state.ready for state in backends.values()):
                ready.append(entry_id)
            elif entry_id in required:
                missing.append(entry_id)
            drift += [entry_id for state in backends.values() if state.state == "ready (drift)"]
            legacy += [entry_id for state in backends.values() if state.state == "ready (legacy)"]
        missing += [r for r in required if r not in states]
        if missing:
            self.add("catalog.readiness", FAIL, "Required catalog entries are not ready on any backend: "
                     + ", ".join(sorted(set(missing))) + ".", "Run `pai edh catalog` for the reason and the fix of "
                     "each entry (edh.catalog.required lists them).", entries=rows)
        elif ready:
            self.add("catalog.readiness", PASS, f"{len(ready)} of {len(states)} catalog entries are ready: "
                     + ", ".join(ready) + ".", entries=rows)
        else:
            self.add("catalog.readiness", SKIP, "No catalog entry is ready on Batch or EKS here (none is deployed "
                     "or visible to you); `pai edh catalog` shows why.", entries=rows)
        if drift:
            self.add("catalog.drift", WARN, "Deployed entries differ from this checkout's lock: "
                     + ", ".join(sorted(set(drift))) + ".", "Pull the team's catalog, or ask the PAI administrator "
                     "to apply edh-on-aws/infra (and edh-on-aws/eks) with the current lock.")
        else:
            self.add("catalog.drift", PASS if ready else SKIP,
                     "The deployed entries match the lock." if ready else "No entry is deployed.")
        if legacy:
            self.add("catalog.contract", WARN, "Deployed entries run without the run contract (no run records, "
                     "status or failure outputs): " + ", ".join(sorted(set(legacy))) + ".",
                     "The PAI administrator runs `pai edh admin catalog images --build --write-lock` and applies "
                     "edh-on-aws/infra.")
        else:
            self.add("catalog.contract", PASS if ready else SKIP,
                     "Deployed entries carry the run contract." if ready else "No entry is deployed.")

    def _check_definitions(self, definitions, err, prefix, cluster_id) -> None:
        if definitions is None and err is None:
            self.add("batch.definitions", FAIL, "Your token cannot list Batch job definitions.", REMEDIATION_SCOPE)
            return
        if err is not None:
            self.add("batch.definitions", FAIL, f"Listing job definitions failed: {_short(err)}", REMEDIATION_RETRY)
            return
        ours = [d for d in definitions if str(d.get("jobDefinitionName", "")).startswith(prefix)
                and (d.get("tags") or {}).get("edh:ClusterId") != cluster_id]
        names = sorted({str(d.get("jobDefinitionName")) for d in ours})
        multi = sorted({str(d.get("jobDefinitionName")) for d in ours
                        if d.get("type") == "multinode" or d.get("nodeProperties")})
        if multi:
            self.add("batch.definitions", FAIL, "Multi-node job definitions are visible to EDH: " + ", ".join(multi) + ".",
                     "The front door supports single-node definitions only: remove their edh:visibility tag.",
                     visible=names)
        elif not names:
            self.add("batch.definitions", WARN, f"No PAI job definition ({prefix}*) is visible to you in EDH.",
                     "The PAI admin deploys catalog entries in edh-on-aws/infra (the catalog lock, catalog_images and "
                     "catalog_enabled); `terraform output catalog_front_door` names why an entry is not deployed.")
        else:
            self.add("batch.definitions", PASS, "Visible PAI job definitions: " + ", ".join(names) + ".")

    # -- release -------------------------------------------------------------------------------------------
    def check_release(self, ssm_release) -> None:
        api = self._api_release
        if not ssm_release and not api:
            self.add("edh.version", SKIP, "The EDH release could not be read: over REST, EDH reports it only in the "
                     "tags of its own Batch resources, which needs a working token with the Batch scope.",
                     "Run `pai edh doctor --aws` to read /edh/<cluster_id>/configuration/Version.")
            return
        release, source = (ssm_release, "ssm") if ssm_release else (api, "api")
        recorded = _field(self.settings, "edh_version")
        details = {"release": release, "source": source, "api_release": api if ssm_release and api else None,
                   "edh_version_setting": recorded if recorded and recorded != release else None}
        if ssm_release and api and api != ssm_release:
            self.add("edh.version", WARN, f"SSM reports EDH {ssm_release}, EDH's own Batch resources {api}.",
                     "Ask an EDH administrator whether an upgrade is in progress.", **details)
        elif recorded and recorded != release:
            self.add("edh.version", WARN, f"EDH {release}, but edh.version (written by `pai edh init`) says "
                     f"{recorded}.", "After an EDH upgrade, run `pai edh init --cluster-id <cluster_id>` again; "
                     "a new cluster also needs a new login.", **details)
        elif SUPPORTED_RELEASE.match(release):
            self.add("edh.version", PASS, f"EDH {release}.", **details)
        else:
            self.add("edh.version", WARN, f"EDH {release}: this integration is tested with EDH {TESTED_RELEASE}.",
                     "Use EDH 26.11.x, or validate the integration on this release first.", **details)

    # -- AWS -----------------------------------------------------------------------------------------------
    def run_aws(self) -> None:
        later = ["edh.ready", "edh.account-region", "edh.high-scale", "edh.endpoint", "iam.guardrail",
                 "capacity.targeted", "network.bpa"] + (["edh.team"] if self._team else [])
        try:
            session = self.aws_session() if callable(self.aws_session) else self.aws_session
            if session is None:
                raise RuntimeError("no AWS session")
            identity = session.client("sts").get_caller_identity()
        except Exception as exc:  # noqa: BLE001
            self.add("aws.identity", FAIL, f"No usable AWS credentials: {_short(exc)}",
                     "Sign in to AWS (for example `aws sso login`), or set edh.awsProfile.")
            self.skip(later, "needs AWS credentials")
            self.check_release(None)
            return
        arn = str(identity.get("Arn", ""))
        account = str(identity.get("Account", ""))
        region = getattr(session, "region_name", None) or _field(self.settings, "region")
        self.ctx_aws = {"account": account, "partition": arn.split(":")[1] if arn.count(":") > 1 else "aws",
                        "region": region}
        if INSTANCE_SESSION_RE.search(arn):
            self.add("aws.identity", WARN, f"Your AWS identity {arn} is an EC2 instance role, not your own identity.",
                     "On an EDH desktop, submit training through `pai edh batch submit`; run the `--aws` checks with "
                     "your own AWS sign-in.", account=account, region=region)
        else:
            self.add("aws.identity", PASS, f"AWS identity {arn} in {region}.", account=account, region=region)
        self._check_software(session)
        values = self._ssm(session)
        self.check_release(values.get("configuration/Version") if values else None)
        if values is None:
            self.skip(["iam.guardrail", "network.bpa"], "needs the EDH SSM parameters")
            self._check_capacity(session)
            return
        self._check_team_aws(values)
        self._check_guardrail(session, values)
        self._check_capacity(session)
        self._check_bpa(session, values)
        self._check_eks_aws(session, values)

    def _check_eks_aws(self, session, values) -> None:
        """eks.cluster and eks.access-entry for every front door the team records (edh.eks), read only: Kubernetes 1.36
        or later, no public API endpoint open to every address, and EDH's controller role with exactly the submitter
        group and no access policy (its only rights are the job namespace's Role)."""
        from pai.edh import eks_backend

        team = eks_backend.team_settings(self.settings)
        if not team.clusters:
            return
        role_arn = str((values or {}).get("configuration/ControllerIAMRoleArn") or "")
        try:
            eks = session.client("eks")
        except Exception as exc:  # noqa: BLE001
            self.add("eks.cluster", SKIP, f"No EKS client: {_short(exc)}")
            return
        for name in sorted(team.clusters):
            try:
                cluster = eks.describe_cluster(name=name).get("cluster") or {}
            except Exception as exc:  # noqa: BLE001
                denied = _aws_code(exc) in _AWS_DENIED
                self.add(f"eks.cluster:{name}", SKIP if denied else FAIL, f"Describing EKS cluster {name} failed: "
                         f"{_short(exc)}", "Your AWS identity needs eks:DescribeCluster (read only)." if denied else
                         "Check edh.eks (pai edh init --refresh) and the Region.")
                continue
            problems = []
            version = eks_backend.version_tuple(cluster.get("version"))
            if version is None or version < eks_backend.MIN_KUBERNETES:
                problems.append(f"Kubernetes {cluster.get('version')} is below 1.36 (the front door's admission "
                                "policies need it)")
            vpc = cluster.get("resourcesVpcConfig") or {}
            open_cidrs = [c for c in vpc.get("publicAccessCidrs") or [] if c in ("0.0.0.0/0", "::/0")]
            if vpc.get("endpointPublicAccess") and open_cidrs:
                problems.append("its public API endpoint is open to every address")
            if vpc.get("endpointPrivateAccess") is False:
                problems.append("its private API endpoint is off, so EDH's controller cannot reach it inside the VPC")
            if problems:
                self.add(f"eks.cluster:{name}", FAIL, f"EKS cluster {name}: " + "; ".join(problems) + ".",
                         "Fix the cluster's own root (for Cosmos: eks_kubernetes_version, "
                         "eks_endpoint_public_access_cidrs), then apply edh-on-aws/eks again.")
            else:
                self.add(f"eks.cluster:{name}", PASS, f"EKS cluster {name}: Kubernetes {cluster.get('version')}, "
                         "API endpoint " + ("private and restricted public" if vpc.get("endpointPublicAccess")
                                            else "private only") + ".")
            if not role_arn:
                self.add(f"eks.access-entry:{name}", SKIP, "EDH's controller role ARN is not known (SSM "
                         "configuration/ControllerIAMRoleArn).")
                continue
            try:
                entry = eks.describe_access_entry(clusterName=name, principalArn=role_arn).get("accessEntry") or {}
                policies = eks.list_associated_access_policies(clusterName=name, principalArn=role_arn) \
                    .get("associatedAccessPolicies") or []
            except Exception as exc:  # noqa: BLE001
                code = _aws_code(exc)
                if code == "ResourceNotFoundException":
                    self.add(f"eks.access-entry:{name}", FAIL, f"EKS cluster {name} has no access entry for EDH's "
                             "controller role: EDH cannot submit jobs there.", "Apply edh-on-aws/eks for this cluster.")
                else:
                    self.add(f"eks.access-entry:{name}", SKIP, f"The access entry could not be read: {_short(exc)}",
                             "Your AWS identity needs eks:DescribeAccessEntry and "
                             "eks:ListAssociatedAccessPolicies (read only).")
                continue
            groups = sorted(entry.get("kubernetesGroups") or [])
            if policies or groups != ["pai-edh-submitters"]:
                self.add(f"eks.access-entry:{name}", FAIL, f"EDH's controller role on {name} has groups "
                         f"{groups or 'none'} and {len(policies)} access policies; the front door gives it exactly "
                         "the group pai-edh-submitters and no access policy.",
                         "Remove the extra access policies or groups (they give EDH rights outside the job "
                         "namespace), then apply edh-on-aws/eks again.",
                         policies=[p.get("policyArn") for p in policies] or None)
            else:
                self.add(f"eks.access-entry:{name}", PASS, f"EDH's controller role on {name}: group "
                         "pai-edh-submitters only, no access policy.")

    def _check_software(self, session) -> None:
        """The PAI desktop software (software.*): pai.edh.cmd_install.software_checks, read only."""
        try:
            from pai.edh import cmd_install
        except ImportError:  # pragma: no cover - ships with pai
            return
        try:
            items = cmd_install.software_checks(session, self.settings)
        except Exception as exc:  # noqa: BLE001 - a broken check must not stop the doctor
            self.add("software.settings", WARN, f"The PAI desktop software could not be checked: {_short(exc)}",
                     REMEDIATION_RETRY)
            return
        for item in items:
            self.add(item["key"], item["status"], item["message"], item.get("remediation", ""),
                     **(item.get("details") or {}))

    def _ssm(self, session):
        cluster_id = _field(self.settings, "cluster_id")
        prefix = f"/edh/{cluster_id}"
        keys = ["cdk_completed", "configuration/Version", "configuration/Region", "configuration/ClusterId",
                "configuration/AWSAccountId", "configuration/LoadBalancerDNSName", "configuration/ControllerIAMRole",
                "configuration/ControllerIAMRoleArn", "configuration/VpcId", "configuration/PublicSubnets",
                "configuration/PrivateSubnets", "dcv/high_scale_enabled", "dcv/frontend_nlb_dns"]
        dependents = ["edh.account-region", "edh.high-scale", "edh.endpoint"]
        values = {}
        try:
            ssm = session.client("ssm")
            for i in range(0, len(keys), 10):
                resp = ssm.get_parameters(Names=[f"{prefix}/{k}" for k in keys[i:i + 10]])
                for param in resp.get("Parameters") or []:
                    values[str(param["Name"])[len(prefix) + 1:]] = param.get("Value")
        except Exception as exc:  # noqa: BLE001
            denied = _aws_code(exc) in _AWS_DENIED
            self.add("edh.ready", SKIP if denied else FAIL, f"Reading {prefix}/ failed: {_short(exc)}",
                     f"Your AWS identity needs ssm:GetParameters on parameter{prefix}/*.")
            self.skip(dependents, "needs the EDH SSM parameters")
            return None
        if not values:
            self.add("edh.ready", FAIL, f"No EDH parameters under {prefix}/ in this account and Region.",
                     "Check the cluster id, the Region (edh.region) and the AWS account of your session.")
            self.skip(dependents, "needs the EDH SSM parameters")
            return None
        if values.get("cdk_completed") == "true":
            self.add("edh.ready", PASS, f"EDH cluster {cluster_id} finished installing.")
        else:
            self.add("edh.ready", FAIL, f"EDH cluster {cluster_id} has not finished installing (cdk_completed is "
                     f"{values.get('cdk_completed')!r}).", "Wait for the EDH installation to complete.")
        problems = []
        if values.get("configuration/Region") and values["configuration/Region"] != self.ctx_aws["region"]:
            problems.append(f"EDH runs in {values['configuration/Region']}, your AWS session uses "
                            f"{self.ctx_aws['region']}")
        if values.get("configuration/AWSAccountId") and values["configuration/AWSAccountId"] != self.ctx_aws["account"]:
            problems.append("EDH runs in another AWS account than your AWS session")
        if problems:
            self.add("edh.account-region", FAIL, _sentence("; ".join(problems)),
                     "EDH and PAI share one account and Region: set edh.region and edh.awsProfile.")
        else:
            self.add("edh.account-region", PASS, "EDH and your AWS session share the account and Region.")
        if values.get("dcv/high_scale_enabled") == "true":
            self.add("edh.high-scale", PASS, "DCV high scale is on (DCV gateway on port 443).")
        else:
            self.add("edh.high-scale", WARN, "DCV high scale is off: there is no DCV gateway on port 443, so "
                     "`pai edh desktop connect` is best effort.", "Ask an EDH administrator about DCV high scale.")
        _, host, _ = split_endpoint(_field(self.settings, "endpoint"))
        registered = str(values.get("configuration/LoadBalancerDNSName") or "").strip().lower().rstrip(".")
        if not registered:
            self.add("edh.endpoint", WARN, "EDH has no LoadBalancerDNSName parameter.",
                     "Ask an EDH administrator to check the cluster's configuration.")
        elif registered == host.lower():
            self.add("edh.endpoint", PASS, "Your endpoint is the cluster's registered portal name.")
        else:
            self.add("edh.endpoint", WARN, f"Your endpoint host {host} differs from the cluster's registered portal "
                     f"name {registered}.", "Use the portal URL that EDH records (`pai edh init` writes it). When an "
                     "EDH administrator moves the portal to a new DNS name, EDH's procedure also updates "
                     "/edh/<cluster_id>/configuration/LoadBalancerDNSName.")
        return values

    def _check_team_aws(self, values) -> None:
        """The settings that `pai edh init` wrote, against EDH's SSM record of the cluster (read only)."""
        if not self._team:
            return
        s = self.settings
        vpc, recorded_vpc = _field(s, "vpc_id"), values.get("configuration/VpcId")
        subnets = {str(x.get("id")) for x in (_field(s, "desktop_subnets") or ()) if isinstance(x, dict)}
        private = set(re.findall(r"subnet-[0-9a-f]{8,17}", str(values.get("configuration/PrivateSubnets") or "")))
        problems, notes = [], []
        if vpc and recorded_vpc and vpc != recorded_vpc:
            problems.append(f"the VPC setting (edh.vpcId) is {vpc}, but EDH's VPC is {recorded_vpc}: the settings "
                            "belong to another cluster")
        if subnets and private and subnets != private:
            gone, new = sorted(subnets - private), sorted(private - subnets)
            notes.append("the desktop subnets (edh.desktopSubnets) differ from EDH's private subnets"
                         + (f" (no longer EDH's: {', '.join(gone)})" if gone else "")
                         + (f" (not in the settings: {', '.join(new)})" if new else ""))
        details = {"vpc_id": recorded_vpc, "private_subnets": len(private) or None}
        if problems:
            self.add("edh.team", FAIL, _sentence("; ".join(problems + notes)),
                     REMEDIATION_INIT.replace("once per team", "again"), **details)
        elif notes:
            self.add("edh.team", WARN, _sentence("; ".join(notes)), REMEDIATION_INIT.replace("once per team", "again"),
                     **details)
        else:
            self.add("edh.team", PASS, "The team settings match EDH's record of the cluster (VPC and desktop "
                     "subnets).", **details)

    def _check_guardrail(self, session, values) -> None:
        role_arn = values.get("configuration/ControllerIAMRoleArn")
        role_name = values.get("configuration/ControllerIAMRole")
        cluster_id = _field(self.settings, "cluster_id")
        if not role_arn:
            self.add("iam.guardrail", SKIP, "EDH's controller role is not in SSM.")
            return
        iam = session.client("iam")
        aws = self.ctx_aws
        base = f"arn:{aws['partition']}:ec2:{aws['region']}:{aws['account']}"
        protected = [{"ContextKeyName": "aws:ResourceTag/pai:protected", "ContextKeyValues": ["true"],
                      "ContextKeyType": "string"}]
        control = [{"ContextKeyName": "aws:ResourceTag/edh:ClusterId", "ContextKeyValues": [str(cluster_id)],
                    "ContextKeyType": "string"}]
        try:
            instance = iam.simulate_principal_policy(
                PolicySourceArn=role_arn, ActionNames=["ec2:StopInstances", "ec2:TerminateInstances"],
                ResourceArns=[f"{base}:instance/i-00000000000000000"], ContextEntries=protected)
            capacity = iam.simulate_principal_policy(
                PolicySourceArn=role_arn, ActionNames=["ec2:CancelCapacityReservation"],
                ResourceArns=[f"{base}:capacity-reservation/cr-11111111111111111"], ContextEntries=protected)
            baseline = iam.simulate_principal_policy(
                PolicySourceArn=role_arn, ActionNames=["ec2:TerminateInstances"],
                ResourceArns=[f"{base}:instance/i-00000000000000000"], ContextEntries=control)
        except Exception as exc:  # noqa: BLE001
            if _aws_code(exc) in _AWS_DENIED:
                self._guardrail_by_attachment(iam, role_name, "iam:SimulatePrincipalPolicy is not allowed")
            else:
                self.add("iam.guardrail", SKIP, f"The IAM policy simulation failed: {_short(exc)}")
            self._guardrail_extra_roles(iam, cluster_id, session)
            return
        results = (instance.get("EvaluationResults") or []) + (capacity.get("EvaluationResults") or [])
        decisions = {r.get("EvalActionName"): r.get("EvalDecision") for r in results}
        control_decision = next((r.get("EvalDecision") for r in baseline.get("EvaluationResults") or []), None)
        allowed = sorted(a for a, d in decisions.items() if d == "allowed")
        by_scp = any((r.get("OrganizationsDecisionDetail") or {}).get("AllowedByOrganizations") is False
                     for r in results)
        sources = sorted({m.get("SourcePolicyId") for r in results if r.get("EvalDecision") == "explicitDeny"
                          for m in (r.get("MatchedStatements") or []) if m.get("SourcePolicyId")})
        details = {"role": role_name, "decisions": decisions, "control": control_decision}
        if allowed:
            self.add("iam.guardrail", FAIL, "EDH's controller role may still use " + ", ".join(allowed) + " on "
                     "pai:protected resources: the guardrail policy is not attached.", "An EDH administrator attaches "
                     "the PAI guardrail policy to EDH's controller role (one-time setup step OP-I1). PAI deploys "
                     "nothing into EDH's network until it is attached.", **details)
        elif decisions and all(d == "explicitDeny" for d in decisions.values()):
            how = "a service control policy" if by_scp else (", ".join(sources) if sources else "an explicit deny")
            if control_decision != "allowed":
                self.add("iam.guardrail", WARN, f"Denied by {how}, but the control simulation (an EDH-tagged instance) "
                         f"is {control_decision}, so the result cannot tell the guardrail from a broader deny.",
                         "Check the deny policies on EDH's controller role.", **details)
            else:
                self.add("iam.guardrail", PASS, f"pai:protected resources are denied to EDH's controller role by {how}.",
                         **details)
                if _reserved(self.settings) or _field(self.settings, "availability_default") == "reserved":
                    self._check_desktop_exemption(iam, role_arn, base)
        else:
            self.add("iam.guardrail", WARN, "The simulation did not return an explicit deny for every action.",
                     "Check the guardrail attachment on EDH's controller role (one-time setup step OP-I1).",
                     **details)
        self._guardrail_extra_roles(iam, cluster_id, session)

    def _check_desktop_exemption(self, iam, role_arn, base) -> None:
        """The guardrail's exemption for reserved desktops, by IAM policy simulation (one-time setup step
        OP-I1.1): EDH may launch into reservations tagged pai:capacity-use=edh-desktops, and into no other
        pai:protected reservation, and may never cancel, modify or re-tag them."""
        resource = f"{base}:capacity-reservation/*"  # the simulator takes the reservation's tags from the context

        def decisions(actions, tags):
            context = [{"ContextKeyName": f"aws:ResourceTag/{k}", "ContextKeyValues": [v], "ContextKeyType": "string"}
                       for k, v in tags.items()]
            reply = iam.simulate_principal_policy(PolicySourceArn=role_arn, ActionNames=list(actions),
                                                  ResourceArns=[resource], ContextEntries=context)
            return {r.get("EvalActionName"): r.get("EvalDecision") for r in reply.get("EvaluationResults") or []}

        try:
            untagged = decisions(["ec2:RunInstances"], {"pai:protected": "true"}).get("ec2:RunInstances")
            tagged = decisions(["ec2:RunInstances"], DESKTOP_RESERVATION_TAGS).get("ec2:RunInstances")
            changes = decisions(RESERVATION_CHANGE_ACTIONS, DESKTOP_RESERVATION_TAGS)
        except Exception as exc:  # noqa: BLE001
            self.add("iam.desktop-reservations", SKIP, f"The reserved-desktop exemption cannot be simulated: "
                     f"{_aws_code(exc) or _short(exc)}.", "Grant iam:SimulatePrincipalPolicy on EDH's controller role, "
                     "or run `pai edh admin bundle verify --aws` (one-time setup step OP-I1.1).")
            return
        open_changes = [a for a in RESERVATION_CHANGE_ACTIONS if changes.get(a) != "explicitDeny"]
        details = {"launch_without_desktop_tag": untagged, "launch_with_desktop_tag": tagged,
                   "changes": changes or None}
        problems = []
        if tagged == "explicitDeny":
            problems.append("a launch into a reservation tagged pai:capacity-use=edh-desktops is denied: the attached "
                            "guardrail revision has no desktop exemption, so reserved desktops cannot start")
        elif tagged != "allowed":
            problems.append(f"a launch into a reservation tagged pai:capacity-use=edh-desktops is "
                            f"{tagged or 'not evaluated'}: EDH's own controller policy, a permissions boundary or a "
                            "service control policy refuses it, so reserved desktops cannot start")
        if untagged != "explicitDeny":
            problems.append(f"a launch into a pai:protected reservation without the desktop tag is "
                            f"{untagged or 'not evaluated'}, not denied")
        if open_changes:
            problems.append(", ".join(open_changes) + " on a desktop reservation "
                            + ("is" if len(open_changes) == 1 else "are") + " not denied")
        if problems:
            self.add("iam.desktop-reservations", FAIL, _sentence("; ".join(problems)),
                     "An EDH administrator attaches the current guardrail revision (one-time setup step OP-I1); "
                     "`pai edh admin bundle verify --aws` repeats this simulation (OP-I1.1).", **details)
        else:
            self.add("iam.desktop-reservations", PASS, "EDH may launch reserved desktops only into reservations "
                     "tagged pai:capacity-use=edh-desktops, and may not cancel, modify or re-tag them.", **details)

    def _guardrail_by_attachment(self, iam, role_name, why) -> None:
        try:
            names = _attached_policy_names(iam, role_name)
        except Exception as exc:  # noqa: BLE001
            self.add("iam.guardrail", SKIP, f"The guardrail cannot be verified: {why}, and listing the role's policies "
                     f"failed ({_aws_code(exc) or _short(exc)}).",
                     "Grant iam:SimulatePrincipalPolicy or iam:ListAttachedRolePolicies on EDH's roles.")
            return
        found = [n for n in names if "edh-guardrail" in n.lower()]
        if found:
            self.add("iam.guardrail", PASS, f"Guardrail policy attached to EDH's controller role: {', '.join(found)} "
                     f"(checked by attachment list: {why}).", role=role_name)
        else:
            self.add("iam.guardrail", FAIL, f"No guardrail policy is attached to EDH's controller role (checked by "
                     f"attachment list, which cannot see a service control policy: {why}).",
                     "An EDH administrator attaches the PAI guardrail policy (one-time setup step OP-I1).",
                     role=role_name)

    def _capture_role(self, session, cluster_id) -> str | None:
        """The role of EDH's Spot interruption capture function, which may create and deregister images
        account-wide (lambda:GetFunctionConfiguration, read only); None when the cluster has no such function or
        it cannot be read."""
        if session is None:
            return None
        try:
            role_arn = session.client("lambda").get_function_configuration(
                FunctionName=f"{cluster_id}-SpotInterruptionCapture").get("Role")
        except Exception:  # noqa: BLE001 - no such function, no permission: nothing to recommend
            return None
        name = str(role_arn or "").rsplit("/", 1)[-1]
        return name if re.fullmatch(r"[A-Za-z0-9+=,.@_-]{1,64}", name) else None

    def _guardrail_extra_roles(self, iam, cluster_id, session=None) -> None:
        missing, checked = [], []
        names_to_check = [f"{cluster_id}-{suffix}" for suffix in ("DcvPlacementRole", "CapacityExecutorRole",
                                                                  "VdiPoolReconcilerRole")]
        capture = self._capture_role(session, cluster_id)
        if capture and capture not in names_to_check:
            names_to_check.append(capture)
        for name in names_to_check:
            try:
                names = _attached_policy_names(iam, name)
            except Exception as exc:  # noqa: BLE001
                if _aws_code(exc) == "NoSuchEntity":
                    continue
                return  # no permission: the controller result stands on its own
            checked.append(name)
            if not any("edh-guardrail" in n.lower() for n in names):
                missing.append(name)
        if missing:
            self.add("iam.guardrail-lambdas", WARN, "Recommended: the guardrail is not attached to "
                     + ", ".join(missing) + ".", "An EDH administrator also attaches the guardrail to EDH roles "
                     "with account-wide EC2, capacity or image rights (guardrail_extra_role_names in "
                     "edh-on-aws/infra), such as the role of EDH's Spot interruption capture function.",
                     roles=checked)
        elif checked:
            self.add("iam.guardrail-lambdas", PASS, "The guardrail is attached to " + ", ".join(checked) + ".")

    def _check_capacity(self, session) -> None:
        try:
            ec2 = session.client("ec2")
            tagged = _pages(ec2.describe_capacity_reservations, "CapacityReservations",
                            Filters=[{"Name": "tag:pai:protected", "Values": ["true"]}])
        except Exception as exc:  # noqa: BLE001
            self.add("capacity.targeted", SKIP, f"Capacity reservations cannot be listed ({_aws_code(exc) or _short(exc)}).",
                     "Grant ec2:DescribeCapacityReservations.")
            return
        states = ("active", "pending", "scheduled", "assessing")
        live = [c for c in tagged if c.get("State") in states and _tags(c).get("pai:protected") == "true"]
        open_ones = sorted(str(c.get("CapacityReservationId")) for c in live if c.get("InstanceMatchCriteria") != "targeted")
        desktop = sorted(str(c.get("CapacityReservationId")) for c in live
                         if _tags(c).get("pai:capacity-use") == DESKTOP_RESERVATION_TAGS["pai:capacity-use"])
        try:
            designated = _pages(ec2.describe_capacity_reservations, "CapacityReservations",
                                Filters=[{"Name": "tag:pai:capacity-use",
                                          "Values": [DESKTOP_RESERVATION_TAGS["pai:capacity-use"]]}])
        except Exception:  # noqa: BLE001 - an optional refinement only
            designated = []
        unprotected = sorted(str(c.get("CapacityReservationId")) for c in designated if c.get("State") in states
                             and _tags(c).get("pai:capacity-use") == DESKTOP_RESERVATION_TAGS["pai:capacity-use"]
                             and _tags(c).get("pai:protected") != "true")
        details = {"reservations": len(live), "desktop_reservations": desktop or None,
                   "desktop_without_protected_tag": unprotected or None}
        if open_ones:
            self.add("capacity.targeted", FAIL, "PAI capacity reservations with open match criteria: "
                     + ", ".join(open_ones) + ". Any matching launch in the account consumes them, EDH desktops "
                     "included.", "Change them to targeted (`aws ec2 modify-capacity-reservation "
                     "--instance-match-criteria targeted`, where supported) or recreate them as targeted.", **details)
        elif unprotected:
            self.add("capacity.targeted", WARN, "Reservations tagged pai:capacity-use=edh-desktops without "
                     "pai:protected=true: " + ", ".join(unprotected) + ". The guardrail does not stop EDH's roles from "
                     "cancelling or modifying them.", "Reservations that back desktops carry both tags: apply "
                     "edh-on-aws/infra (it tags the reservations it creates or lists in "
                     "existing_capacity_reservation_ids).", **details)
        else:
            for_desktops = f"; {len(desktop)} back reserved desktops (pai:capacity-use=edh-desktops)" if desktop else ""
            self.add("capacity.targeted", PASS, f"{len(live)} PAI capacity reservation(s), all targeted{for_desktops}.",
                     **details)
        reserved = _reserved(self.settings)
        if reserved and reserved.get("capacity_reservation_id"):
            self._check_reserved(ec2, reserved)

    def _check_reserved(self, ec2, reserved) -> None:
        crid = reserved["capacity_reservation_id"]
        try:
            items = ec2.describe_capacity_reservations(CapacityReservationIds=[crid]).get("CapacityReservations") or []
        except Exception as exc:  # noqa: BLE001
            code = _aws_code(exc)
            if code in _AWS_DENIED:
                self.add("capacity.reserved", SKIP, "The capacity reservation cannot be read.",
                         "Grant ec2:DescribeCapacityReservations.")
            else:
                self.add("capacity.reserved", FAIL, f"Capacity reservation {crid} cannot be read ({code or _short(exc)}).",
                         "Check edh.reserved.capacityReservationId and the Region.")
            return
        if not items:
            self.add("capacity.reserved", FAIL, f"Capacity reservation {crid} does not exist.",
                     "Check edh.reserved.capacityReservationId and the Region.")
            return
        cr = items[0]
        tags = {t.get("Key"): t.get("Value") for t in cr.get("Tags") or []}
        az = cr.get("AvailabilityZone")
        problems, notes = [], []
        if cr.get("State") != "active":
            problems.append(f"its state is {cr.get('State')}")
        if cr.get("InstanceMatchCriteria") != "targeted":
            problems.append("it is not targeted, so any matching launch can consume it")
        if tags.get("pai:protected") != "true":
            problems.append("it is not tagged pai:protected=true, so the guardrail does not protect it")
        elif tags.get("pai:capacity-use") != DESKTOP_RESERVATION_TAGS["pai:capacity-use"]:
            problems.append("it is not tagged pai:capacity-use=edh-desktops, so the guardrail denies EDH's launches of "
                            "reserved desktops into it")
        edh_keys = sorted(str(k) for k in tags if str(k).startswith("edh:"))
        if edh_keys:
            problems.append("EDH created it (it carries " + ", ".join(edh_keys) + "), and reserved desktops use "
                            "PAI-owned reservations only")
        if reserved.get("instance_type") and cr.get("InstanceType") != reserved["instance_type"]:
            problems.append(f"it reserves {cr.get('InstanceType')}, not {reserved['instance_type']}")
        if cr.get("Tenancy") not in (None, "default"):
            problems.append(f"its tenancy is {cr.get('Tenancy')}, while EDH desktops launch with default tenancy")
        if reserved.get("subnet_id"):
            try:
                subnets = ec2.describe_subnets(SubnetIds=[reserved["subnet_id"]]).get("Subnets") or []
            except Exception as exc:  # noqa: BLE001
                subnets = None
                if _aws_code(exc) == "InvalidSubnetID.NotFound":
                    problems.append(f"subnet {reserved['subnet_id']} does not exist")
                else:
                    notes.append(f"subnet {reserved['subnet_id']} could not be read ({_aws_code(exc) or 'error'})")
            if subnets == []:
                problems.append(f"subnet {reserved['subnet_id']} does not exist")
            elif subnets:
                subnet = subnets[0]
                if subnet.get("AvailabilityZone") != az:
                    problems.append(f"subnet {reserved['subnet_id']} is in {subnet.get('AvailabilityZone')}, the "
                                    f"reservation in {az}")
                if subnet.get("MapPublicIpOnLaunch"):
                    problems.append(f"subnet {reserved['subnet_id']} assigns public IP addresses")
        end = parse_time(cr.get("EndDate"))
        if end is not None and end <= self.now:
            problems.append(f"it ended at {_iso(end)}")
        elif end is not None and end - self.now < RESERVATION_WARN:
            notes.append(f"it ends in {_human_delta(end - self.now)} ({_iso(end)})")
        configured_end = parse_time(reserved.get("ends_at"))
        if end is not None and configured_end is not None and abs((end - configured_end).total_seconds()) > 60:
            notes.append(f"edh.reserved.endsAt ({_iso(configured_end)}) differs from the reservation's end ({_iso(end)})")
        if cr.get("AvailableInstanceCount") == 0:
            notes.append("every reserved instance is in use")
        details = {"capacity_reservation_id": crid, "instance_type": cr.get("InstanceType"), "availability_zone": az,
                   "end_date": _iso(end), "available": cr.get("AvailableInstanceCount"),
                   "total": cr.get("TotalInstanceCount")}
        if problems:
            self.add("capacity.reserved", FAIL, f"Reservation {crid}: " + "; ".join(problems) + ".",
                     "Reserved desktops need an active, targeted reservation that PAI owns, tagged pai:protected=true "
                     "and pai:capacity-use=edh-desktops (edh-on-aws/infra adds both tags to the reservations it "
                     "creates or lists in existing_capacity_reservation_ids), and a private subnet in its "
                     "Availability Zone: fix the reservation or the edh.reserved block.", **details)
        elif notes:
            self.add("capacity.reserved", WARN, f"Reservation {crid}: " + "; ".join(notes) + ".",
                     RESERVATION_END_FIX, **details)
        else:
            self.add("capacity.reserved", PASS, f"Reservation {crid} is active, targeted, protected and designated "
                     "for desktops; "
                     f"{cr.get('AvailableInstanceCount')} of {cr.get('TotalInstanceCount')} free; ends "
                     f"{_iso(end) or 'never'}.", **details)

    def _check_bpa(self, session, values) -> None:
        try:
            ec2 = session.client("ec2")
            options = ec2.describe_vpc_block_public_access_options().get("VpcBlockPublicAccessOptions") or {}
        except Exception as exc:  # noqa: BLE001
            self.add("network.bpa", SKIP, f"VPC Block Public Access cannot be read ({_aws_code(exc) or _short(exc)}).",
                     "Grant ec2:DescribeVpcBlockPublicAccessOptions and ec2:DescribeVpcBlockPublicAccessExclusions.")
            return
        mode = options.get("InternetGatewayBlockMode") or "off"
        if mode == "off":
            self.add("network.bpa", PASS, "VPC Block Public Access is off in this Region.", mode=mode)
            return
        vpc_id = values.get("configuration/VpcId")
        try:
            exclusions = _pages(ec2.describe_vpc_block_public_access_exclusions, "VpcBlockPublicAccessExclusions",
                                MaxResults=1000)
            balancers = _pages(session.client("elbv2").describe_load_balancers, "LoadBalancers", marker=True)
        except Exception as exc:  # noqa: BLE001
            self.add("network.bpa", SKIP, f"VPC Block Public Access is {mode}, but its exclusions or EDH's load "
                     f"balancers cannot be read ({_aws_code(exc) or _short(exc)}).",
                     "Grant ec2:DescribeVpcBlockPublicAccessExclusions and elasticloadbalancing:DescribeLoadBalancers.",
                     mode=mode)
            return
        active = [e for e in exclusions if e.get("State") in ACTIVE_EXCLUSION_STATES]
        exposed = [lb for lb in balancers if lb.get("Scheme") == "internet-facing"
                   and (not vpc_id or lb.get("VpcId") == vpc_id)]
        portal = str(values.get("configuration/LoadBalancerDNSName") or "").lower()
        frontend = str(values.get("dcv/frontend_nlb_dns") or "").lower()
        blocked, open_roles, other = [], [], []
        for lb in exposed:
            dns = str(lb.get("DNSName") or "").lower()
            name = str(lb.get("LoadBalancerName") or "")
            if lb.get("Type") == "application" or (portal and dns == portal):
                role = "portal"
            elif (frontend and dns == frontend) or "dcv-frontend" in name:
                role = "DCV gateway"
            else:
                role = None
            subnets = [z.get("SubnetId") for z in lb.get("AvailabilityZones") or [] if z.get("SubnetId")]
            missing = [s for s in subnets if not _excluded(s, vpc_id, active, ("allow-bidirectional",))]
            if role is None:
                if missing:
                    other.append(name)
            elif missing:
                blocked.append({"load_balancer": name, "role": role, "subnets": missing})
            else:
                open_roles.append(role)
        vpc_wide = sorted(str(e.get("ExclusionId")) for e in active
                          if vpc_id and str(e.get("ResourceArn", "")).endswith(f":vpc/{vpc_id}"))
        pai_excluded = self._pai_subnets_excluded(ec2, vpc_id, active)
        egress_blocked = self._nat_blocked(ec2, vpc_id, active) if mode == "block-bidirectional" else []
        details = {"mode": mode, "exclusions_allowed": options.get("ExclusionsAllowed"), "blocked": blocked or None,
                   "vpc_wide_exclusions": vpc_wide or None, "pai_subnets_excluded": pai_excluded or None,
                   "nat_subnets_blocked": egress_blocked or None, "other_blocked_load_balancers": other or None}
        if blocked or egress_blocked:
            parts = [f"the {b['role']} ({b['load_balancer']}) in subnets {', '.join(b['subnets'])}" for b in blocked]
            if egress_blocked:
                parts.append("internet egress through the NAT gateways in subnets " + ", ".join(egress_blocked))
            if options.get("ExclusionsAllowed") == "not-allowed":
                fix = ("Exclusions are not allowed in this account: connect over a private network (VPN, AWS Direct "
                       "Connect, or Session Manager port forwarding to EDH's controller).")
            else:
                fix = ("An EDH administrator excludes exactly the listed subnets (one-time setup step OP-N10; "
                       "vpc_bpa_subnet_exclusions in edh-on-aws/infra), for example `aws ec2 "
                       "create-vpc-block-public-access-exclusion --subnet-id <subnet-id> "
                       "--internet-gateway-exclusion-mode allow-bidirectional` (allow-egress for a NAT gateway "
                       "subnet). Or keep them blocked and connect over a private network.")
            self.add("network.bpa", FAIL, f"VPC Block Public Access ({mode}) blocks " + "; ".join(parts) + ".", fix,
                     **details)
        elif vpc_wide or pai_excluded:
            what = []
            if vpc_wide:
                what.append("a VPC-wide exclusion (" + ", ".join(vpc_wide) + ") also opens the PAI subnets")
            if pai_excluded:
                what.append("PAI subnets carry exclusions they do not need: " + ", ".join(pai_excluded))
            self.add("network.bpa", WARN, f"VPC Block Public Access ({mode}): " + "; ".join(what) + ".",
                     "Replace VPC-wide exclusions with subnet exclusions for the load balancer subnets; PAI subnets "
                     "are private and need none.", **details)
        elif not exposed:
            self.add("network.bpa", PASS, f"VPC Block Public Access ({mode}); EDH has no internet-facing load balancer, "
                     "so connect over your private network.", **details)
        else:
            self.add("network.bpa", PASS, f"VPC Block Public Access ({mode}); subnet exclusions cover the "
                     + " and ".join(sorted(set(open_roles))) + ".", **details)

    def _pai_subnets_excluded(self, ec2, vpc_id, active) -> list[str]:
        filters = [{"Name": "tag:pai:protected", "Values": ["true"]}]
        if vpc_id:
            filters.append({"Name": "vpc-id", "Values": [vpc_id]})
        try:
            subnets = _pages(ec2.describe_subnets, "Subnets", Filters=filters)
        except Exception:  # noqa: BLE001 - an optional refinement only
            return []
        explicit = {str(e.get("ResourceArn", "")).rsplit("/", 1)[-1] for e in active
                    if ":subnet/" in str(e.get("ResourceArn", ""))}
        return sorted(str(s.get("SubnetId")) for s in subnets if s.get("SubnetId") in explicit)

    def _nat_blocked(self, ec2, vpc_id, active) -> list[str]:
        if not vpc_id:
            return []
        try:
            nats = _pages(ec2.describe_nat_gateways, "NatGateways", Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])
        except Exception:  # noqa: BLE001 - an optional refinement only
            return []
        subnets = sorted({str(n.get("SubnetId")) for n in nats if n.get("State") == "available" and n.get("SubnetId")})
        return [s for s in subnets if not _excluded(s, vpc_id, active, ("allow-bidirectional", "allow-egress"))]


# ---------------------------------------------------------------------------------------------------------
# Construction, rendering and the commands
# ---------------------------------------------------------------------------------------------------------

def build_doctor(cluster_id=None, timeout: float = 10.0, obj: dict | None = None) -> Doctor:
    """A doctor wired to the shared settings, token store and client (``obj`` may inject any of them)."""
    obj = obj or {}
    settings = obj.get("settings")
    if settings is None:
        from pai.edh.config import load_settings

        try:
            settings = load_settings(cluster_id)
        except Exception as exc:  # noqa: BLE001 - reported as cfg.resolve
            return Doctor(None, settings_error=exc)
    store, client = obj.get("store"), obj.get("client")
    if store is None:
        if client is not None and getattr(client, "store", None) is not None:
            store = client.store
        else:
            from pai.edh.credentials import TokenStore

            store = TokenStore(settings)
    if client is None:
        from pai.edh.client import EdhClient

        # auto_renew=False: the doctor reads only, so it never renews the token.
        client = EdhClient(settings, store=store, auto_renew=False, timeout=max(timeout, 1.0))

    def aws_session():
        import boto3
        from pai import config as pai_config

        region = _field(settings, "region") or pai_config.resolve_region()
        return boto3.session.Session(profile_name=_field(settings, "aws_profile"), region_name=region)

    return Doctor(settings, client=client, store=store, probes=obj.get("probes") or Probes(timeout),
                  aws_session=obj.get("aws_session") or aws_session)


def result_data(doctor: Doctor) -> dict:
    return {"checks": [c.as_dict() for c in doctor.checks], "counts": doctor.counts()}


_COLORS = {PASS: "green", WARN: "yellow", FAIL: "red", SKIP: "blue"}


def render_text(doctor: Doctor, echo=click.secho) -> None:
    settings = doctor.settings
    title = "EDH integration doctor"
    if settings is not None:
        title += f" (cluster {_field(settings, 'cluster_id', default='?')}, user {_field(settings, 'user', default='?')})"
    echo(scrub(title), bold=True)
    width = max([len(c.key) for c in doctor.checks] + [10])
    for check in doctor.checks:
        echo(f"  [{check.status.upper()}] ", fg=_COLORS[check.status], nl=False)
        echo(scrub(f"{check.key.ljust(width)}  {check.message}"))
        if check.remediation and check.status in (WARN, FAIL):
            echo(scrub(f"{'':{width + 11}}fix: {check.remediation}"))
    for warning in doctor.warnings:
        echo(scrub(f"warning: {warning}"), fg="yellow", err=True)
    counts = doctor.counts()
    echo(f"Summary: {counts[PASS]} pass, {counts[WARN]} warn, {counts[FAIL]} fail, {counts[SKIP]} skip", bold=True)


def edh_configured(environ=None) -> bool:
    """True when the user opted into EDH: PAI_EDH_* variables, a non-empty edh block, or a login state file."""
    env = os.environ if environ is None else environ
    if any(env.get(name) for name in ("PAI_EDH_ENDPOINT", "PAI_EDH_CLUSTER", "PAI_EDH_TOKEN")):
        return True
    try:
        from pai import config as pai_config

        block = pai_config.get("edh") or {}
    except Exception:  # noqa: BLE001 - no config.json, no EDH block
        block = {}
    if isinstance(block, dict) and (block.get("clusterId") or block.get("cluster_id") or block.get("endpoint")):
        return True
    try:
        from pai.edh.credentials import state_dir

        return any(state_dir(env).glob("edh-*.json"))
    except Exception:  # noqa: BLE001
        return False


def pai_doctor_section(identity_arn=None, doctor: Doctor | None = None) -> bool:
    """The EDH part of `pai doctor`: the token-based checks only, reported as warnings.

    `pai doctor` keeps its own exit semantics (the AWS prerequisites decide them), so a failing EDH check is
    shown as a warning with its remediation and a pointer to `pai edh doctor`, which exits 9 for it. Returns
    False when an EDH check failed (for information; `pai doctor` does not count it).
    """
    from pai import helpers

    if identity_arn and INSTANCE_SESSION_RE.search(str(identity_arn)):
        helpers.warn("        WARNING: your AWS identity is an EC2 instance role. On an EDH desktop that is the")
        helpers.warn("        desktop's shared role, not you: submit training through `pai edh batch submit`.")
    doctor = doctor or build_doctor()
    doctor.run(aws=False)
    for check in doctor.checks:
        line = scrub(f"{check.key}: {check.message}")
        if check.status == PASS:
            helpers.pass_msg(line)
        elif check.status == FAIL:
            helpers.warn(f"  [WARN] EDH check failed: {line}")
            if check.remediation:
                helpers.info(scrub(f"        Remediation: {check.remediation}"))
        elif check.status == WARN:
            helpers.warn(f"  [WARN] {line}")
        else:
            helpers.info(f"  [SKIP] {line}")
    if doctor.failed:
        helpers.warn(f"        {doctor.counts()[FAIL]} EDH check(s) failed. They do not change this preflight's "
                     "result; `pai edh doctor` reports them (exit 9).")
    helpers.info("        Full report with the AWS-side checks: pai edh doctor --aws")
    return not doctor.failed


@click.command(name="doctor")
@click.option("--aws", "use_aws", is_flag=True,
              help="Also check the AWS side with your own AWS credentials (read-only): SSM and the team settings, "
                   "the guardrail, capacity reservations, VPC Block Public Access.")
@click.option("--json", "as_json", is_flag=True, default=False,
              help="Print one JSON document (envelope pai.edh/v1); also PAI_EDH_OUTPUT=json.")
@click.option("--cluster-id", default=None, metavar="ID", help="EDH cluster id (overrides the configuration).")
@click.option("--timeout", type=float, default=10.0, show_default=True, help="Network timeout in seconds.")
@click.pass_context
def doctor_command(ctx, use_aws, as_json, cluster_id, timeout):
    """Check the EDH integration end to end. Read-only; exits 9 when a check fails.

    \b
    Without --aws: endpoint, TLS, the team settings of `pai edh init`, token
    (validity, expiry, scope for every command), EDH release, the desktop
    stack (a PAI GPU stack, else EDH's default Ubuntu 24.04 stack), its
    profile and its single-GPU g6e and g7 sizes, project, budget, your
    desktops and the Batch front door.
    With --aws: also the /edh/<cluster_id>/ SSM parameters (and the team
    settings against them), the guardrail on EDH's roles (with the exemption
    for reserved desktops), PAI capacity reservations (targeted, tagged
    pai:protected=true and pai:capacity-use=edh-desktops) and VPC Block
    Public Access.
    """
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    as_json = bool(as_json or obj.get("json")) or os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json"
    doctor = build_doctor(cluster_id or obj.get("cluster_id"), timeout, obj)
    doctor.run(aws=use_aws)
    if as_json:
        from pai.edh import output

        error = None
        if doctor.failed:
            error = {"code": "checks-failed", "exit": EXIT_CHECKS_FAILED,
                     "message": f"{doctor.counts()[FAIL]} check(s) failed"}
        output.emit(result_data(doctor), "json", command="doctor", warnings=doctor.warnings, error=error,
                    ok=not doctor.failed)
    else:
        render_text(doctor)
    if doctor.failed:
        ctx.exit(EXIT_CHECKS_FAILED)


def register(group: click.Group) -> None:
    """Register `doctor` on the `pai edh` group."""
    group.add_command(doctor_command)
