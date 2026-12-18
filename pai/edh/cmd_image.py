"""`pai edh image`: bake, list and show the PAI desktop images.

bake
    Bakes a PAI desktop image the EDH-native way, with your own EDH token (``pai edh login``) and your own AWS
    credentials. Images are optional: they speed up desktops for teams that have an EDH admin to register them.

    1. Creates a temporary builder desktop through EDH's API, on EDH's own Ubuntu 24.04 x86_64 software stack, in
       the EDH project for image bakes (``pai-image-bake``; ``--project`` or ``edh.imageBakeProject`` choose
       another one). The token's user owns the builder, as with any desktop.
    2. Waits until EDH's bootstrap has finished: EDH installs the cluster's NVIDIA GRID driver, DCV and its own
       packages. PAI never installs, upgrades or replaces the driver and never changes the kernel, so the image
       carries the driver and the kernel that EDH installed.
    3. Runs PAI's own SSM Command documents on the builder with SSM Run Command (the documents that
       ``edh-on-aws/infra`` deploys): ``image-prepare``, then ``setup``, the same stages that
       ``pai edh desktop install`` runs on any desktop, then the recipe's add-ons, then ``image-generalize``. It
       sends no other document and no shell command.
    4. Stops the builder through EDH and creates a private AMI from it with EC2 ``CreateImage``. The AMI and its
       snapshots are tagged ``pai:stack``, ``pai:protected=true`` and, on the AMI, ``pai:validated=false``; they
       carry no ``edh:`` tag keys, so EDH's image clean-up never selects them.
    5. Deletes the builder desktop through EDH and prints the next step,
       ``pai edh admin stack create --from-image <ami-id>``.

    Without ``--execute`` the command is a dry run: it reads EDH's catalog, the deployed PAI documents and the
    instance type, and prints the plan with the exact EDH and SSM requests; nothing is created. While the bake
    runs, EDH holds the builder inside a schedule window that covers the time limits; after that window EDH
    stops an abandoned builder once it is idle. A failed bake deletes the builder unless
    ``--keep-builder-on-failure`` is given.

list / show
    PAI images in this account and Region (tag ``pai:stack``), with their slot in the version catalog
    (SSM ``/physical-ai/edh/images/<stack>``: N is the AMI on the EDH stack, N-1 the rollback target).
    ``pai edh admin stack create|register|rollover|retire`` maintains that catalog. ``list --builders`` finds
    builder desktops that an interrupted bake left behind.

AWS calls use your own credentials (SigV4 through the default chain, or ``edh.awsProfile``) in EDH's Region; the
Region is never guessed, and the shared role of an EDH desktop is refused for the bake.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

# Exit codes of the `pai edh` output contract.
EXIT_OK = 0
EXIT_ABORTED = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_EDH = 5
EXIT_TIMEOUT = 6
EXIT_TRANSPORT = 7
EXIT_CONFLICT = 8
EXIT_CHECKS_FAILED = 9
EXIT_NAMES = {
    0: "ok", 1: "aborted", 2: "usage", 3: "auth", 4: "not-found", 5: "edh-error",
    6: "timeout", 7: "transport", 8: "conflict", 9: "checks-failed",
}
SCHEMA = "pai.edh/v1"

DEFAULT_RECIPE = "pai-isaacsim6"
PROJECT = "physical-ai"
COMPONENT = "edh-images"
CATALOG_PREFIX = f"/{PROJECT}/edh/images"
CATALOG_SCHEMA = "pai.edh.image-catalog/v1"
# The settings parameter of PAI's desktop software (edh-on-aws/infra): document names, release, log group.
DESKTOP_SOFTWARE_PARAMETER = f"/{PROJECT}/edh/desktop-software"
DESKTOP_SOFTWARE_SCHEMA = "pai.edh.desktop-software/"
# Bake logs of earlier drafts; `show --manifest` still looks there for images that carry no newer log reference.
LEGACY_BAKE_LOG_GROUP = f"/{PROJECT}/edh/image-bake"

DEFAULT_BAKE_PROJECT = "pai-image-bake"   # the EDH project of builder desktops (one-time setup)
BUILDER_NAME_PREFIX = "paibake"           # EDH desktop names are letters and digits only
DEFAULT_BOOT_TIMEOUT = "75m"
DEFAULT_BAKE_TIMEOUT = "4h"
TYPICAL_BAKE_HOURS = 2.5
BASE_OS, BASE_ARCH, UBUNTU_RELEASE = "ubuntu2404", "x86_64", "24.04"
EDH_INSTALLER = "SOCA_DEFAULT_INSTALLER"  # created_by of the software stacks that EDH's installer seeds
DOC_PREPARE, DOC_SETUP, DOC_GENERALIZE = "image-prepare", "setup", "image-generalize"
PER_USER_ADDONS = ("isaaclab-image",)    # fill one user's own storage; generalization removes that again
DELIVERY_TIMEOUT = {DOC_SETUP: 1800}     # SendCommand TimeoutSeconds; 600 for the others
DEFAULT_DELIVERY_TIMEOUT = 600
WATCH_POLL_SECONDS = 20
BOOT_POLL_SECONDS = 30
HEARTBEAT_SECONDS = 300
WINDOW_MARGIN_MINUTES = 60
STOP_WAIT = {"Delay": 15, "MaxAttempts": 80}
IMAGE_WAIT = {"Delay": 30, "MaxAttempts": 360}
UUID_LOOKUP_ATTEMPTS = 3
UUID_LOOKUP_DELAY = 10
LINUX_DESKTOP_LIMIT = 4                   # EDH's per-user limit of Linux desktops (stopped ones count)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
TERMINAL_COMMAND_STATES = ("Success", "Failed", "Cancelled", "TimedOut")
FAILED_PLUGIN_STATES = ("Failed", "TimedOut", "Cancelled")
THROTTLING_CODES = ("ThrottlingException", "Throttling", "TooManyRequestsException", "RequestLimitExceeded")
DENIED_CODES = ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedException")

RECIPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
STACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
AMI_RE = re.compile(r"^ami-[0-9a-f]{8,17}$")
INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
INSTANCE_TYPE_RE = re.compile(r"^[a-z0-9-]+\.[a-z0-9]+$")
VERSIONS_LINE_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
DURATION_RE = re.compile(r"^(\d+)\s*([smh]?)$")
RECIPE_VERSION_RE = re.compile(r"^\d{4}\.\d{1,2}\.\d{1,3}$")
EDH_RELEASE_RE = re.compile(r"^\d{2}\.\d{1,2}\.\d{1,3}$")
STAGES_RE = re.compile(r"^(all|[a-z]{3,12}(,[a-z]{3,12}){0,5})$")
ADDONS_RE = re.compile(r"^([a-z0-9-]{2,24}(,[a-z0-9-]{2,24}){0,9})?$")
EDH_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
DOCUMENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,128}$")
LOG_GROUP_RE = re.compile(r"^[A-Za-z0-9_./#-]{1,512}$")
PIN_LINE_RE = re.compile(r"readonly PIN_([A-Z][A-Z0-9_]*)='([^'\n]{0,200})'")
# Values that PAI's renderer writes into every step: where a document may run, and the image-bake project.
TARGET_RULE_RE = re.compile(r"\bPAI_TARGET_RULE='([a-z-]{1,40})'")
BAKE_PROJECT_LINE_RE = re.compile(r"\bSITE_IMAGE_BAKE_PROJECT='([A-Za-z0-9_.-]{1,64})'")
# Target rules under which a document runs on an EDH desktop of the image-bake project.
BAKE_DESKTOP_RULES = ("desktop", "desktop-or-builder", "builder-or-bake-desktop", "bake-desktop")
MARKED_JSON_RE = re.compile(r"\bPAI-IMAGE-(MANIFEST|BUILDER)\s+(\{.*\})\s*$")
LEGACY_MANIFEST_RE = re.compile(r"\bPAI-(?:IMAGE-)?MANIFEST\s+(\{.*\})\s*$")
SAFE_FACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:@-]{0,127}$")
# An AWS session of an EC2 instance role: the session name is the instance id (for example an EDH desktop's role).
INSTANCE_SESSION_RE = re.compile(r":assumed-role/[^/]+/i-[0-9a-f]{8,17}$")
_ESCAPES_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|[\x80-\x9f]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

REQUIRED_VERSION_KEYS = ("RECIPE_VERSION", "UBUNTU_RELEASE", "BASE_OS", "BASE_ARCH", "BUILDER_INSTANCE_TYPE",
                         "BUILDER_DISK_GB", "SETUP_STAGES", "EDH_VERSION")
NOT_DEPLOYED_HINT = ("Whoever did the one-time setup applies edh-on-aws/infra with enable_desktop_software = true "
                     "and enable_desktop_image_documents = true: it creates PAI's SSM documents, their log group, the "
                     f"settings parameter {DESKTOP_SOFTWARE_PARAMETER} and the image policy.")
PROJECT_HINT = ("An EDH administrator does this once (optional part of one-time setup step OP-C4.1): create the "
                "project {project} for the group pai-image-owners, add EDH's default Ubuntu 24.04 (x86_64) software "
                "stack to it, and add the PAI maintainers to pai-image-owners. --project (or edh.imageBakeProject) "
                "names another project.")
POLICY_HINT = ("Your AWS identity needs the PAI image policy that edh-on-aws/infra creates "
               "(pai-<environment>-edh-<cluster_id>-desktop-image): SSM Run Command of the PAI documents on desktops of the "
               "image-bake project, EC2 CreateImage of those desktops and tags on the new image. See "
               "edh-on-aws/images/pai-isaacsim6/README.md.")
STEP_EXIT_HINTS = {
    64: "The SSM Agent on the builder is too old for the PAI documents, or a parameter was refused.",
    65: "The PAI document refused the builder as a target (not an EDH desktop of this cluster in the image-bake "
        "project, or not Ubuntu 24.04 x86_64).",
    69: "A prerequisite of the step is missing or failed earlier in this bake.",
    73: "Another PAI job held the builder.",
    75: "EDH's bootstrap did not finish on the builder in time. PAI does not work around EDH's bootstrap: check "
        "the builder's bootstrap in the EDH portal, then bake again.",
    143: "The run was cancelled.",
}
STEP_EXIT_CODES = {64: EXIT_USAGE, 65: EXIT_USAGE, 69: EXIT_EDH, 70: EXIT_CONFLICT, 73: EXIT_CONFLICT,
                   75: EXIT_TIMEOUT, 143: EXIT_ABORTED}

# Indirections that tests replace.
_sleep = time.sleep
_monotonic = time.monotonic


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Invocation context, errors and output (shared with cmd_stack)
# ---------------------------------------------------------------------------

class Exit(Exception):
    """A clean, expected end of a command with an exit code and a message."""

    def __init__(self, code, message, hint=None, data=None, stage=None, edh_status=None, request_id=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.data = data
        self.stage = stage
        self.edh_status = edh_status
        self.request_id = request_id


def redact(text) -> str:
    """Scrub credentials from text before it is printed (shared scrubber when available)."""
    try:
        from pai.edh.credentials import redact as shared_redact
    except ImportError:
        shared_redact = None
    text = str(text)
    if shared_redact is not None:
        return shared_redact(text)
    return re.sub(r"edh_[A-Za-z0-9!@#$%^&*_=+-]{20,}", "edh_[REDACTED]", text)


def clean_remote(text, limit: int | None = None) -> str:
    """Text that came from a remote host (SSM output), without terminal escape sequences or control characters."""
    text = _ESCAPES_RE.sub("", str(text or "")).replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    return text if limit is None else text[:limit]


def _interactive() -> bool:
    return sys.stdin.isatty()


def _emit_json(command: str, data, warnings, error: dict | None = None) -> None:
    """One pai.edh/v1 envelope on stdout (the shared writer when available)."""
    try:
        from pai.edh.output import emit
    except ImportError:
        emit = None
    if emit is not None:
        emit(data, "json", command=command, warnings=list(warnings), error=error, ok=error is None)
        return
    payload = {"schema": SCHEMA, "command": command, "ok": error is None, "data": data,
               "warnings": [redact(w) for w in warnings], "error": error}
    click.echo(redact(json.dumps(payload, indent=2, sort_keys=True, default=str)))


def aws_error_exit(exc) -> Exit | None:
    """Map a boto3/botocore exception to an Exit, or None if it is not an AWS error."""
    try:
        from botocore import exceptions as bce
    except ImportError:  # pragma: no cover - boto3 is a dependency of pai
        return None
    credential_errors = tuple(getattr(bce, name) for name in (
        "NoCredentialsError", "PartialCredentialsError", "TokenRetrievalError", "SSOTokenLoadError",
        "UnauthorizedSSOTokenError") if hasattr(bce, name))
    if isinstance(exc, credential_errors):
        return Exit(EXIT_AUTH, "no usable AWS credentials",
                    hint="Sign in (for example `aws sso login`) or set AWS_PROFILE or edh.awsProfile.")
    if isinstance(exc, bce.WaiterError):
        return Exit(EXIT_TIMEOUT, f"timed out waiting for AWS: {exc}")
    if isinstance(exc, (bce.EndpointConnectionError, bce.ConnectTimeoutError)):
        return Exit(EXIT_TRANSPORT, f"cannot reach the AWS endpoint: {exc}")
    if isinstance(exc, bce.ClientError):
        error = exc.response.get("Error", {})
        code = error.get("Code", "Unknown")
        message = str(error.get("Message", ""))[:400]
        operation = getattr(exc, "operation_name", "AWS call")
        if code in DENIED_CODES or code == "AuthFailure":
            return Exit(EXIT_AUTH, f"AWS denied {operation}: {message or code}",
                        hint="Use AWS credentials with the permissions listed in edh-on-aws/images/pai-isaacsim6/README.md.")
        if code in ("ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId", "RequestExpired"):
            return Exit(EXIT_AUTH, f"AWS credentials expired or invalid ({code})",
                        hint="Refresh your AWS session (for example `aws sso login`).")
        if code in ("InsufficientInstanceCapacity", "InsufficientCapacity"):
            return Exit(EXIT_EDH, f"AWS has no capacity right now: {message}",
                        hint="Retry later, or pass another single-GPU --instance-type that the stack allows.")
        return Exit(EXIT_EDH, f"AWS error in {operation}: {code}: {message}")
    if isinstance(exc, bce.BotoCoreError):
        return Exit(EXIT_TRANSPORT, f"AWS client error: {exc}")
    return None


def client_error_code(exc) -> str | None:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code")
    return None


class Invocation:
    """One `pai edh` invocation: settings, AWS session, output mode, warnings and exit handling.

    Tests inject ``settings`` and ``aws_session`` (and, for EDH commands, ``client``) through ``ctx.obj``.
    """

    def __init__(self, ctx, command, as_json=False):
        self.ctx = ctx
        self.command = command
        self.obj = ctx.obj if isinstance(ctx.obj, dict) else {}
        env_json = os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json"
        self.json = bool(as_json or self.obj.get("json") or env_json)
        self.warnings: list = []
        self._settings = self.obj.get("settings")
        self._aws = self.obj.get("aws_session")

    @property
    def settings(self):
        if self._settings is None:
            try:
                from pai.edh.config import load_settings
                self._settings = load_settings(cluster_id=self.obj.get("cluster_id"))
            except ValueError as exc:
                raise Exit(EXIT_USAGE, f"invalid EDH settings: {exc}")
            self.obj["settings"] = self._settings
        return self._settings

    def aws(self):
        """boto3 session with the caller's own credentials (default chain or edh.awsProfile) in EDH's Region.

        The Region is edh.region, else the AWS environment or profile; it is never guessed."""
        if self._aws is None:
            import boto3

            settings = self.settings
            session = boto3.Session(profile_name=getattr(settings, "aws_profile", None) or None,
                                    region_name=getattr(settings, "region", None) or None)
            if not session.region_name:
                raise Exit(EXIT_USAGE, "no AWS Region: set edh.region to EDH's Region (or AWS_DEFAULT_REGION, or a "
                                       "Region in your AWS profile)",
                           hint="PAI images live in EDH's own Region; the CLI never guesses it.")
            self._aws = session
            self.obj["aws_session"] = session
        return self._aws

    def warn(self, message):
        text = redact(message)
        self.warnings.append(text)
        click.secho(f"warning: {text}", fg="yellow", err=True)

    def note(self, message):
        if not self.json:
            click.echo(redact(message), err=True)

    def confirm(self, question, yes):
        """Ask before a change. Without a terminal (or with --json) --yes is required."""
        if yes:
            return
        if self.json or not _interactive():
            raise Exit(EXIT_USAGE, "this command changes resources: re-run it with --yes to confirm",
                       hint="Confirmation prompts need an interactive terminal; --json never prompts.")
        if not click.confirm(redact(question), default=False, err=True):
            raise Exit(EXIT_ABORTED, "aborted, nothing was changed")

    def map_error(self, exc) -> Exit | None:
        """Hook for subclasses (EDH errors); the base maps configuration and AWS errors."""
        try:
            from pai.edh.config import EdhConfigError
        except ImportError:  # pragma: no cover - the shared config module ships with pai
            EdhConfigError = ()
        if EdhConfigError and isinstance(exc, EdhConfigError):
            return Exit(EXIT_USAGE, f"EDH is not configured: {exc}",
                        hint="Set edh.endpoint (or PAI_EDH_ENDPOINT) and sign in with `pai edh login`.")
        return aws_error_exit(exc)

    def execute(self, fn):
        """Run fn() -> (data, lines), render the result and exit with the documented code."""
        try:
            data, lines = fn()
        except Exit as exc:
            self._finish_error(exc)
        except click.exceptions.Exit:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped below or re-raised
            mapped = self.map_error(exc)
            if mapped is None:
                raise
            self._finish_error(mapped)
        else:
            self._finish_ok(data, lines)

    def _finish_ok(self, data, lines):
        if self.json:
            _emit_json(self.command, data, self.warnings)
            return
        for line in lines or ():
            click.echo(redact(line))

    def _finish_error(self, exc):
        message = redact(exc.message)
        if self.json:
            error = {"code": EXIT_NAMES.get(exc.code, "error"), "exit": exc.code, "message": message}
            if exc.hint:
                error["hint"] = redact(exc.hint)
            if exc.stage:
                error["stage"] = exc.stage
            if exc.edh_status:
                error["edh_status"] = exc.edh_status
            if exc.request_id:
                error["edh_request_id"] = exc.request_id
            _emit_json(self.command, exc.data, self.warnings, error)
        else:
            click.secho(f"error: {message}", fg="red", err=True)
            if exc.hint:
                click.echo(redact(exc.hint), err=True)
            if exc.request_id:
                click.echo(f"EDH request id: {exc.request_id}", err=True)
        self.ctx.exit(exc.code)


def json_option(f):
    return click.option("--json", "as_json", is_flag=True, default=False,
                        help="Print one JSON document (envelope pai.edh/v1) instead of text.")(f)


def table(headers, rows) -> list:
    rows = [["" if c is None else str(c) for c in row] for row in rows]
    widths = [max(len(str(h)), *(len(r[i]) for r in rows)) if rows else len(str(h)) for i, h in enumerate(headers)]
    lines = ["  ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    for row in rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return lines


def parse_duration(text, label="duration") -> int:
    match = DURATION_RE.match(str(text).strip().lower())
    if not match:
        raise Exit(EXIT_USAGE, f"invalid {label} {text!r}: use for example 90s, 30m or 4h")
    value, unit = int(match.group(1)), match.group(2) or "s"
    return value * {"s": 1, "m": 60, "h": 3600}[unit]


def tag_dict(tags) -> dict:
    return {t.get("Key"): t.get("Value") for t in (tags or []) if t.get("Key")}


def tag_list(tags: dict) -> list:
    return [{"Key": k, "Value": str(v)} for k, v in tags.items() if v not in (None, "")]


def _minutes(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"


# ---------------------------------------------------------------------------
# Image recipes (edh-on-aws/images/<recipe>/versions.env)
# ---------------------------------------------------------------------------

def repo_root() -> Path:
    try:
        from pai.config import REPO_ROOT
        return Path(REPO_ROOT)
    except Exception:  # pragma: no cover - only outside a repository checkout
        return Path(__file__).resolve().parents[2]


def images_dir() -> Path:
    return repo_root() / "edh-on-aws" / "images"


def read_versions(path: Path) -> dict:
    """Parse a recipe's versions.env: plain KEY=VALUE lines, never sourced."""
    values = {}
    for number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = VERSIONS_LINE_RE.match(line)
        if not match:
            raise Exit(EXIT_USAGE, f"{path}:{number}: cannot parse {raw!r} (expected KEY=VALUE)")
        values[match.group(1)] = match.group(2)
    return values


def load_recipe(name: str) -> tuple:
    """Return (recipe directory, values) after checking the recipe: Ubuntu 24.04 x86_64, a builder size and
    disk, the setup stages and the add-ons."""
    if not RECIPE_RE.match(name or ""):
        raise Exit(EXIT_USAGE, f"invalid recipe name {name!r}")
    directory = images_dir() / name
    path = directory / "versions.env"
    if not path.is_file():
        raise Exit(EXIT_USAGE, f"no image recipe {name!r}: expected {path}")
    versions = read_versions(path)
    missing = [k for k in REQUIRED_VERSION_KEYS if not versions.get(k)]
    if missing:
        raise Exit(EXIT_USAGE, f"{path} misses {', '.join(missing)}")
    if (versions["UBUNTU_RELEASE"], versions["BASE_OS"], versions["BASE_ARCH"]) != (UBUNTU_RELEASE, BASE_OS, BASE_ARCH):
        raise Exit(EXIT_USAGE, f"{path}: PAI GPU desktop images are Ubuntu {UBUNTU_RELEASE} {BASE_ARCH} (EDH's "
                               f"{BASE_OS} base)")
    checks = (("RECIPE_VERSION", RECIPE_VERSION_RE, "a version such as 2026.12.3"),
              ("BUILDER_INSTANCE_TYPE", INSTANCE_TYPE_RE, "an EC2 instance type"),
              ("SETUP_STAGES", STAGES_RE, "all or a comma list of stages"),
              ("EDH_VERSION", EDH_RELEASE_RE, "an EDH release such as 26.11.0"))
    for key, pattern, what in checks:
        if not pattern.match(versions[key]):
            raise Exit(EXIT_USAGE, f"{path}: {key} must be {what}")
    if not ADDONS_RE.match(versions.get("ADDONS", "")):
        raise Exit(EXIT_USAGE, f"{path}: ADDONS must be empty or a comma list of add-on names")
    if not versions["BUILDER_DISK_GB"].isdigit() or not 100 <= int(versions["BUILDER_DISK_GB"]) <= 2000:
        raise Exit(EXIT_USAGE, f"{path}: BUILDER_DISK_GB must be a size in GiB from 100 to 2000")
    return directory, versions


# ---------------------------------------------------------------------------
# Version catalog in SSM (/physical-ai/edh/images/<stack>, N and N-1)
# ---------------------------------------------------------------------------

def catalog_parameter(stack: str) -> str:
    if not STACK_NAME_RE.match(stack or ""):
        raise Exit(EXIT_USAGE, f"invalid stack name {stack!r}: use lower-case letters, digits, '.', '_' or '-'")
    return f"{CATALOG_PREFIX}/{stack}"


def _parse_catalog(name: str, value: str) -> dict:
    try:
        doc = json.loads(value)
    except ValueError:
        raise Exit(EXIT_EDH, f"{name} does not hold JSON; fix or delete it before changing the stack")
    if not isinstance(doc, dict) or doc.get("schema") != CATALOG_SCHEMA:
        raise Exit(EXIT_EDH, f"{name} is not a {CATALOG_SCHEMA} document")
    return doc


def read_catalog(ssm, stack: str) -> dict | None:
    name = catalog_parameter(stack)
    try:
        value = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) == "ParameterNotFound":
            return None
        raise
    return _parse_catalog(name, value)


def read_catalogs(ssm) -> dict:
    """All catalog documents, keyed by stack name."""
    catalogs, token = {}, None
    while True:
        kwargs = {"Path": CATALOG_PREFIX, "Recursive": False}
        if token:
            kwargs["NextToken"] = token
        page = ssm.get_parameters_by_path(**kwargs)
        for parameter in page.get("Parameters", []):
            stack = parameter["Name"].rsplit("/", 1)[-1]
            try:
                catalogs[stack] = _parse_catalog(parameter["Name"], parameter["Value"])
            except Exit:
                continue
        token = page.get("NextToken")
        if not token:
            return catalogs


def catalogs_or_empty(inv, ssm) -> dict:
    """Catalogs for display; a missing permission only costs the catalog column."""
    try:
        return read_catalogs(ssm)
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("AccessDenied", "AccessDeniedException"):
            inv.warn(f"cannot read the version catalog under {CATALOG_PREFIX} (access denied)")
            return {}
        raise


def write_catalog(ssm, stack: str, doc: dict, exists: bool | None = None) -> None:
    """Create or overwrite the catalog parameter (String, Standard tier; tagged when it is created).

    ``exists`` saves a call when the caller knows whether the parameter is there (None: try to create it,
    then overwrite).
    """
    name = catalog_parameter(stack)
    value = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    if len(value.encode()) > 4096:
        raise Exit(EXIT_EDH, f"the catalog document for {stack} exceeds the 4 KB parameter limit")
    description = f"PAI image versions of EDH software stack {stack}: current (N) and previous (N-1) AMI"
    if exists is not True:
        try:
            ssm.put_parameter(Name=name, Value=value, Type="String", Tier="Standard", Description=description,
                              Tags=tag_list({"Project": PROJECT, "Component": COMPONENT, "pai:protected": "true"}))
            return
        except Exception as exc:  # noqa: BLE001
            if client_error_code(exc) != "ParameterAlreadyExists":
                raise
    ssm.put_parameter(Name=name, Value=value, Type="String", Tier="Standard", Description=description,
                      Overwrite=True)


def catalog_entry(image: dict) -> dict:
    """The catalog view of one AMI (DescribeImages item)."""
    tags = tag_dict(image.get("Tags"))
    return {
        "ami_id": image.get("ImageId"),
        "name": image.get("Name"),
        "created": image.get("CreationDate"),
        "recipe_version": tags.get("pai:recipe-version"),
        "isaac_sim": tags.get("pai:isaac-sim"),
        "isaac_lab": tags.get("pai:isaac-lab"),
        "driver": tags.get("pai:driver"),
        "validated": tags.get("pai:validated") == "true",
    }


def new_catalog(stack: str, **meta) -> dict:
    doc = {"schema": CATALOG_SCHEMA, "stack": stack, "status": "active", "current": None, "previous": None}
    doc.update({k: v for k, v in meta.items() if v is not None})
    return doc


def roll_catalog(doc: dict | None, stack: str, entry: dict, live_ami: str | None = None,
                 live_entry: dict | None = None, **meta) -> tuple:
    """Make ``entry`` the current version (N) and keep the version it replaces as N-1.

    ``live_ami`` is the AMI the EDH stack used before the change (None for a new stack). It wins over the
    catalog when the two disagree, because EDH is what desktops are created from. Rolling back is the same
    operation with the N-1 entry. Returns (new document, dropped entries): entries that are neither N nor
    N-1 any more (their AMIs may be deregistered once no desktop needs them).
    """
    doc = json.loads(json.dumps(doc)) if doc else new_catalog(stack)
    doc.update({k: v for k, v in meta.items() if v is not None})
    doc["status"] = "active"
    doc.pop("pending", None)
    doc.pop("retired_at", None)
    before = [doc.get("current"), doc.get("previous")]
    current = doc.get("current")
    if live_ami is None or live_ami == entry["ami_id"]:
        if current and current.get("ami_id") == entry["ami_id"]:
            new_current = {**current, **entry, "since": current.get("since") or _iso()}
            new_previous = doc.get("previous")
        else:
            new_current = {**entry, "since": _iso()}
            new_previous = current
    else:
        if live_entry:
            old = live_entry
        elif current and current.get("ami_id") == live_ami:
            old = current
        else:
            old = {"ami_id": live_ami}
        new_current = {**entry, "since": _iso()}
        new_previous = old
    if new_previous and new_previous.get("ami_id") == new_current["ami_id"]:
        new_previous = None
    doc["current"], doc["previous"] = new_current, new_previous
    kept = {new_current["ami_id"], (new_previous or {}).get("ami_id")}
    dropped = [e for e in before if e and e.get("ami_id") not in kept]
    return doc, dropped


def catalog_slots(catalogs: dict, ami_id: str) -> list:
    """Where an AMI sits in the catalogs: ["pai-isaacsim6:N", "pai-isaacsim6-lite:N-1", ...]."""
    slots = []
    for stack, doc in sorted(catalogs.items()):
        suffix = " (retired)" if doc.get("status") == "retired" else ""
        if (doc.get("current") or {}).get("ami_id") == ami_id:
            slots.append(f"{stack}:N{suffix}")
        if (doc.get("previous") or {}).get("ami_id") == ami_id:
            slots.append(f"{stack}:N-1{suffix}")
    return slots


# ---------------------------------------------------------------------------
# bake: the EDH side (the caller's own regular token; owner-scoped desktop API)
# ---------------------------------------------------------------------------

def _desktop_module():
    from pai.edh import cmd_desktop

    return cmd_desktop


def _exit_from(other) -> Exit:
    """An Exit from an exit-like object of another command module (same fields)."""
    return Exit(getattr(other, "code", EXIT_EDH), getattr(other, "message", str(other)), hint=getattr(other, "hint", None),
                data=getattr(other, "data", None), stage=getattr(other, "stage", None),
                edh_status=getattr(other, "edh_status", None), request_id=getattr(other, "request_id", None))


def edh_error_exit(exc, stage=None) -> Exit | None:
    """Map an EDH client error (or a desktop-module Exit) to an Exit, else None."""
    try:
        from pai.edh.client import EdhError
        cmd_desktop = _desktop_module()
    except ImportError:  # pragma: no cover - both ship with pai
        return None
    if isinstance(exc, cmd_desktop.Exit):
        return _exit_from(exc)
    if isinstance(exc, EdhError):
        return _exit_from(cmd_desktop.exit_from_edh(exc, stage=stage))
    return None


class BakeInvocation(Invocation):
    """Invocation with an EDH client on the caller's own regular token (tests inject ``client``)."""

    def __init__(self, ctx, command, as_json=False):
        super().__init__(ctx, command, as_json)
        self._client = self.obj.get("client")

    @property
    def client(self):
        if self._client is None:
            from pai.edh.client import EdhClient

            self._client = EdhClient(self.settings)
            self.obj["client"] = self._client
        return self._client

    @property
    def user(self) -> str:
        """The EDH user of the token (known after the first EDH call), else the configured user."""
        user = getattr(self.client, "user", None) or getattr(self.settings, "user", None)
        if not user:
            raise Exit(EXIT_AUTH, "no EDH user is known", hint="Run `pai edh login`.")
        return str(user)

    def map_error(self, exc):
        mapped = edh_error_exit(exc)
        return mapped if mapped is not None else super().map_error(exc)


def _edh_call(fn, stage, hint=None):
    """Run one EDH request; EDH errors become an Exit for this stage."""
    try:
        return fn()
    except Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - EDH errors are mapped, everything else is re-raised
        mapped = edh_error_exit(exc, stage=stage)
        if mapped is None:
            raise
        if hint and not mapped.hint:
            mapped.hint = hint
        raise mapped


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _json_field(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value if value is not None else default


def stack_view(raw: dict) -> dict:
    """The fields of a stack in EDH's per-user catalog that the bake uses."""
    profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    allowed = _json_field(profile.get("allowed_instance_types"), {})
    return {
        "id": raw.get("id"),
        "name": raw.get("stack_name"),
        "ami_id": raw.get("ami_id"),
        "arch": raw.get("ami_arch"),
        "base_os": raw.get("ami_base_os"),
        "os_family": raw.get("os_family") or "linux",
        "root_size_gb": _int(raw.get("ami_root_disk_size")),
        "max_root_size_gb": _int(profile.get("max_root_size")),
        "allowed_instance_types": allowed if isinstance(allowed, dict) else {},
        "projects": [p for p in (raw.get("allowed_projects") or []) if isinstance(p, str)],
        "created_by": raw.get("created_by"),
        "is_active": raw.get("is_active", True) is not False,
    }


def user_stacks(inv: BakeInvocation) -> list:
    """The software stacks this user may launch (EDH's per-user view, the user token's scope)."""
    cmd_desktop = _desktop_module()
    message = _edh_call(lambda: inv.client.request("GET", cmd_desktop.P_PERMISSIONS,
                                                   params={"virtual_desktops": "all", "exclude_columns": "thumbnail"}),
                        "catalog")
    stacks = message.get("software_stacks") if isinstance(message, dict) else None
    if not isinstance(stacks, list):
        raise Exit(EXIT_EDH, "EDH did not list the software stacks you may use",
                   hint="The bake must see EDH's Ubuntu 24.04 x86_64 stack in your catalog; check `pai edh doctor`.")
    return [stack_view(s) for s in stacks if isinstance(s, dict)]


def is_edh_ubuntu_stack(stack: dict) -> bool:
    """EDH's own Ubuntu 24.04 x86_64 stack, as EDH's installer seeds it."""
    return stack.get("created_by") == EDH_INSTALLER and stack.get("base_os") == BASE_OS and stack.get("arch") == BASE_ARCH


def choose_base_stack(stacks: list, wanted: str | None, project: str, instance_type: str, disk_gb: int) -> dict:
    """The stack of the builder: --stack (id or exact name), else EDH's own Ubuntu 24.04 x86_64 stack of the
    bake project. Refuses another base OS or architecture, a stack outside the project, a size the stack's
    profile does not allow and a disk outside the stack's limits."""
    hint = PROJECT_HINT.format(project=project)
    active = [s for s in stacks if s["is_active"]]
    if wanted:
        wanted = str(wanted).strip()
        matches = [s for s in active if (str(s["id"]) == wanted if wanted.isdigit() else s["name"] == wanted)]
        if not matches:
            names = sorted(f"{s['name']} (id {s['id']})" for s in active)
            raise Exit(EXIT_NOT_FOUND, f"software stack {wanted!r} is not available to you",
                       hint=("Stacks you can use: " + "; ".join(names)) if names else hint)
        if len(matches) > 1:
            raise Exit(EXIT_USAGE, f"{len(matches)} stacks are named {wanted!r}; pass --stack with the id")
        stack = matches[0]
        if stack["base_os"] != BASE_OS or stack["arch"] != BASE_ARCH:
            raise Exit(EXIT_USAGE, f"stack {stack['name']!r} is {stack['base_os']} {stack['arch']}; PAI images are "
                                   f"baked on Ubuntu {UBUNTU_RELEASE} {BASE_ARCH} ({BASE_OS})")
    else:
        edh_own = [s for s in active if is_edh_ubuntu_stack(s)]
        in_project = [s for s in edh_own if project in s["projects"]]
        if not in_project:
            raise Exit(EXIT_NOT_FOUND,
                       f"EDH's own Ubuntu {UBUNTU_RELEASE} {BASE_ARCH} stack is not attached to project {project}"
                       if edh_own else f"EDH's own Ubuntu {UBUNTU_RELEASE} {BASE_ARCH} stack is not available to you",
                       hint=hint)
        if len(in_project) > 1:
            labels = "; ".join(f"{s['name']} (id {s['id']})" for s in in_project)
            raise Exit(EXIT_USAGE, "several of EDH's own Ubuntu 24.04 x86_64 stacks are in the project; pass --stack",
                       hint="Candidates: " + labels)
        stack = in_project[0]
    if stack["projects"] and project not in stack["projects"]:
        raise Exit(EXIT_USAGE, f"stack {stack['name']!r} is not attached to project {project}", hint=hint)
    allowed = stack["allowed_instance_types"].get(BASE_ARCH) or []
    if allowed and instance_type not in allowed:
        family = instance_type.split(".")[0]
        close = sorted(t for t in allowed if t.split(".")[0] == family)
        raise Exit(EXIT_USAGE, f"{instance_type} is not allowed by the profile of stack {stack['name']!r}",
                   hint=("Allowed in this family: " + ", ".join(close)) if close else None)
    low, high = stack["root_size_gb"], stack["max_root_size_gb"]
    if low and disk_gb < low:
        raise Exit(EXIT_USAGE, f"--disk {disk_gb}: stack {stack['name']!r} needs at least {low} GiB")
    if high and disk_gb > high:
        raise Exit(EXIT_USAGE, f"--disk {disk_gb}: the stack's profile allows at most {high} GiB")
    return stack


def bake_window(settings, minutes: int, now: datetime | None = None) -> tuple:
    """EDH schedule that holds the builder for the bake, and the end of the hold.

    Inside a schedule window EDH neither idle-stops a desktop nor leaves it stopped, so the window covers today
    (and tomorrow when the bake crosses midnight in EDH's schedule time zone) up to the end of the time limits.
    Every other day is 0/0: after the window EDH stops an abandoned builder once it is idle.
    """
    tz_name = getattr(settings, "schedule_timezone", None) or "UTC"
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 - unknown zone or no zone data: EDH's default, UTC
        tz, tz_name = timezone.utc, "UTC"
    local = (now or _now()).astimezone(tz)
    days = {day: {"start": 0, "stop": 0} for day in DAYS}
    end = local.hour * 60 + local.minute + int(minutes)
    days[DAYS[local.weekday()]] = {"start": 0, "stop": min(end, 1440)}
    if end > 1440:
        days[DAYS[(local.weekday() + 1) % 7]] = {"start": 0, "stop": min(end - 1440, 1439)}
    until = (local + timedelta(minutes=int(minutes))).strftime("%a %H:%M") + f" {tz_name}"
    return days, until


ON_DEMAND_SCHEDULE = {day: {"start": 0, "stop": 0} for day in DAYS}


# ---------------------------------------------------------------------------
# bake: the AWS side (PAI's documents, SSM Run Command, EC2 CreateImage)
# ---------------------------------------------------------------------------

def read_desktop_software(ssm, cluster_id: str | None) -> dict:
    """The settings parameter of PAI's desktop software, checked against this cluster."""
    name = DESKTOP_SOFTWARE_PARAMETER
    try:
        value = ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) == "ParameterNotFound":
            raise Exit(EXIT_NOT_FOUND, f"PAI's desktop software is not deployed in this account and Region (no {name})",
                       hint=NOT_DEPLOYED_HINT)
        raise
    try:
        doc = json.loads(value)
    except ValueError:
        raise Exit(EXIT_EDH, f"{name} does not hold JSON")
    if not isinstance(doc, dict) or not str(doc.get("schema", "")).startswith(DESKTOP_SOFTWARE_SCHEMA):
        raise Exit(EXIT_EDH, f"{name} is not a {DESKTOP_SOFTWARE_SCHEMA}<n> document",
                   hint="This pai CLI and the deployed PAI documents may be of different releases.")
    deployed = doc.get("cluster_id")
    if deployed and cluster_id and deployed != cluster_id:
        raise Exit(EXIT_USAGE, f"PAI's desktop software in this account and Region is deployed for EDH cluster "
                               f"{deployed}, not {cluster_id}",
                   hint="Check edh.clusterId and edh.region (or AWS_DEFAULT_REGION) against the one-time setup.")
    if not isinstance(doc.get("documents"), dict):
        raise Exit(EXIT_EDH, f"{name} lists no PAI documents", hint=NOT_DEPLOYED_HINT)
    log_group = doc.get("log_group")
    if log_group not in (None, "") and not LOG_GROUP_RE.match(str(log_group)):
        raise Exit(EXIT_EDH, f"{name} names an invalid log group")
    return doc


def document_name(software: dict, key: str) -> str | None:
    """The deployed name of the PAI document ``key`` (None when the settings do not list it)."""
    entry = software["documents"].get(key)
    name = entry.get("name") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
    if name is None:
        return None
    if not DOCUMENT_NAME_RE.match(name) or name.lower().startswith(("aws", "amazon", "amzn")):
        raise Exit(EXIT_EDH, f"{DESKTOP_SOFTWARE_PARAMETER} names an invalid document for {key}")
    return name


def read_document(ssm, key: str, name: str) -> dict:
    """$DEFAULT of a PAI Command document: its parameters, step names and the pins rendered into its steps."""
    try:
        reply = ssm.get_document(Name=name, DocumentVersion="$DEFAULT", DocumentFormat="JSON")
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("InvalidDocument", "InvalidDocumentVersion"):
            raise Exit(EXIT_NOT_FOUND, f"the PAI document {name} ({key}) does not exist in this account and Region",
                       hint=NOT_DEPLOYED_HINT)
        raise
    if reply.get("Status") not in (None, "Active"):
        raise Exit(EXIT_EDH, f"the PAI document {name} is {reply.get('Status')}, not Active")
    if reply.get("DocumentType") not in (None, "Command"):
        raise Exit(EXIT_EDH, f"{name} is not an SSM Command document")
    try:
        content = json.loads(reply.get("Content") or "{}")
    except ValueError:
        raise Exit(EXIT_EDH, f"the content of {name} is not JSON")
    steps, scripts = [], []
    for step in content.get("mainSteps") or []:
        if isinstance(step, dict):
            steps.append(str(step.get("name") or ""))
            commands = (step.get("inputs") or {}).get("runCommand")
            scripts += [c for c in (commands if isinstance(commands, list) else [commands]) if isinstance(c, str)]
    parameters = content.get("parameters") if isinstance(content.get("parameters"), dict) else {}
    text = "\n".join(scripts)
    pins = dict(PIN_LINE_RE.findall(text))
    rule, project = TARGET_RULE_RE.search(text), BAKE_PROJECT_LINE_RE.search(text)
    return {"key": key, "name": name, "version": reply.get("DocumentVersion"), "parameters": parameters,
            "steps": steps, "pins": pins, "target_rule": rule.group(1) if rule else None,
            "bake_project": project.group(1) if project else None}


def check_documents_for_a_bake_desktop(documents: dict, project: str) -> None:
    """Refuse before anything is created when a deployed document cannot run on an EDH desktop of ``project``:
    its target rule names only driver-free image builders, or it accepts another image-bake project."""
    for key, doc in documents.items():
        rule = doc.get("target_rule")
        if rule is not None and rule not in BAKE_DESKTOP_RULES:
            raise Exit(EXIT_NOT_FOUND, f"the deployed {key} document ({doc['name']}) runs only on driver-free PAI image "
                                       "builders, not on an EDH desktop, so it cannot bake on EDH's bootstrap",
                       hint="Deploy PAI documents whose image documents accept desktops of the image-bake project "
                            "(the one-time setup applies the current edh-on-aws/infra).")
        if doc.get("bake_project") and doc["bake_project"] != project:
            raise Exit(EXIT_USAGE, f"the deployed PAI documents bake only on desktops of EDH project "
                                   f"{doc['bake_project']}, not {project}",
                       hint=f"Pass --project {doc['bake_project']} (or leave it out), or deploy the documents for "
                            f"project {project}.")


def document_parameters(inv, doc: dict, wanted: dict) -> dict:
    """SendCommand parameters: only those the deployed document declares, checked against its own rules."""
    declared, out = doc["parameters"], {}
    for name, value in wanted.items():
        spec = declared.get(name)
        if not isinstance(spec, dict):
            inv.warn(f"the deployed {doc['key']} document has no parameter {name}, so it is not sent (this pai CLI "
                     "and the deployed documents may be of different releases)")
            continue
        allowed = spec.get("allowedValues")
        if isinstance(allowed, list) and value not in allowed:
            raise Exit(EXIT_USAGE, f"{doc['name']} does not accept {name}={value!r} (allowed: {', '.join(map(str, allowed))})")
        pattern = spec.get("allowedPattern")
        if isinstance(pattern, str):
            try:
                ok = re.fullmatch(pattern, value) is not None
            except re.error:
                ok = True  # a pattern only SSM can evaluate: SSM checks it
            if not ok:
                raise Exit(EXIT_USAGE, f"{doc['name']} does not accept {name}={value!r}")
        out[name] = [value]
    return out


def command_request(doc: dict, instance_id: str, parameters: dict, comment: str, log_group: str | None) -> dict:
    """The SendCommand request for one PAI document on the builder: $DEFAULT, one instance, no S3, no SNS."""
    request = {
        "DocumentName": doc["name"], "DocumentVersion": "$DEFAULT", "InstanceIds": [instance_id],
        "Parameters": parameters, "Comment": comment[:100], "MaxConcurrency": "1", "MaxErrors": "0",
        "TimeoutSeconds": DELIVERY_TIMEOUT.get(doc["key"], DEFAULT_DELIVERY_TIMEOUT),
    }
    if log_group:
        request["CloudWatchOutputConfig"] = {"CloudWatchLogGroupName": log_group, "CloudWatchOutputEnabled": True}
    return request


def _ssm_client(session):
    """SSM with adaptive retries: a bake polls for hours and must ride out throttling."""
    try:
        from botocore.config import Config
        return session.client("ssm", config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
    except ImportError:  # pragma: no cover - botocore ships with boto3
        return session.client("ssm")


def watch_command(inv, ssm, command_id: str, instance_id: str, label: str, deadline: float) -> dict:
    """Follow one command until it ends: per-step status lines and a heartbeat; status only from SSM."""
    started = _monotonic()
    heartbeat = started + HEARTBEAT_SECONDS
    seen, status, details, plugins = {}, None, None, []
    while True:
        try:
            invocations = ssm.list_command_invocations(CommandId=command_id, InstanceId=instance_id,
                                                       Details=True).get("CommandInvocations") or []
        except Exception as exc:  # noqa: BLE001
            if client_error_code(exc) not in THROTTLING_CODES:
                raise
            invocations = []
        if invocations:   # right after SendCommand the invocation may not exist yet (eventual consistency)
            item = invocations[0]
            status, details = item.get("Status"), item.get("StatusDetails")
            plugins = [p for p in item.get("CommandPlugins") or [] if isinstance(p, dict)]
            for plugin in plugins:
                name, state = clean_remote(step_name(plugin.get("Name")), 64), plugin.get("Status")
                if name and state and state != "Pending" and seen.get(name) != state:
                    seen[name] = state
                    rc = plugin.get("ResponseCode")
                    code = f" (exit {rc})" if state in FAILED_PLUGIN_STATES and rc not in (None, -1) else ""
                    inv.note(f"  {label:<16} {name:<22} {state}{code}  [{_minutes(_monotonic() - started)}]")
            if status in TERMINAL_COMMAND_STATES:
                return {"command_id": command_id, "status": status, "status_details": details,
                        "plugins": [{"name": clean_remote(step_name(p.get("Name")), 64), "status": p.get("Status"),
                                     "status_details": p.get("StatusDetails"), "rc": p.get("ResponseCode")}
                                    for p in plugins]}
        now = _monotonic()
        if now >= deadline:
            raise Exit(EXIT_TIMEOUT, f"{label} did not finish within the time limit (SSM status {status or 'Pending'})",
                       hint="Raise --timeout for slow downloads; the builder's run is stopped with the builder.",
                       data={"command_id": command_id, "status": status, "status_details": details})
        if now >= heartbeat:
            inv.note(f"  {label}: {status or 'Pending'} for {_minutes(now - started)}")
            heartbeat = now + HEARTBEAT_SECONDS
        _sleep(max(1, min(WATCH_POLL_SECONDS, deadline - now)))


def step_name(plugin) -> str:
    """The PAI step of a Run Command plugin: SSM step names use underscores (plugin s20_base is step s20-base)."""
    return str(plugin or "").replace("_", "-")


def plugin_output(ssm, command_id: str, instance_id: str, plugin: str) -> str:
    """Standard output and error of one step (SSM keeps the first 24,000 characters), without escapes."""
    try:
        reply = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id,
                                           PluginName=str(plugin).replace("-", "_"))
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("InvocationDoesNotExist", "InvalidPluginName"):
            return ""
        raise
    return clean_remote((reply.get("StandardOutputContent") or "") + "\n" + (reply.get("StandardErrorContent") or ""))


def command_failure(result: dict, doc: dict, output: str, log_group: str | None, instance_id: str) -> Exit:
    """The Exit for a PAI document that did not end Success: exit code, reason and the last lines."""
    failing = next((p for p in result["plugins"] if p["status"] in FAILED_PLUGIN_STATES), None)
    rc = failing["rc"] if failing else None
    status, details = result["status"], result.get("status_details")
    lines = [line for line in output.splitlines() if line.strip()]
    reason = next((re.split(r":\s*", line, maxsplit=1)[-1].strip() for line in reversed(lines)
                   if re.match(r"^\s*(FATAL|ERROR)\b", line)), "")
    if details == "AccessDenied":
        code, hint = EXIT_AUTH, POLICY_HINT
    elif details in ("DeliveryTimedOut", "Undeliverable"):
        code, hint = EXIT_TIMEOUT, ("The builder's SSM Agent did not take the command (it went offline, or EDH "
                                    "stopped or rebooted the builder).")
    elif details == "ExecutionTimedOut" or status == "TimedOut":
        code, hint = EXIT_TIMEOUT, "A step ran into its own time limit."
    elif status == "Cancelled":
        code, hint = EXIT_ABORTED, "The run was cancelled."
    elif isinstance(rc, int) and rc in STEP_EXIT_CODES:
        code, hint = STEP_EXIT_CODES[rc], STEP_EXIT_HINTS.get(rc)
    elif failing and failing["name"].endswith("verify"):
        code, hint = EXIT_CHECKS_FAILED, "The checks of the installed software failed; see the lines below."
    else:
        code, hint = EXIT_EDH, None
    where = f" in step {failing['name']} (exit {rc})" if failing else ""
    message = f"{doc['key']} ({doc['name']}) ended {status}{where}" + (f": {reason[:300]}" if reason else "")
    logs = (f"Logs: CloudWatch Logs {log_group}, streams {result['command_id']}/{instance_id}/<step>/stdout."
            if log_group else f"Output: aws ssm get-command-invocation --command-id {result['command_id']} "
                              f"--instance-id {instance_id}")
    tail = "\n".join("  | " + line[:300] for line in lines[-30:])
    return Exit(code, message, hint="\n".join(x for x in (hint, logs, ("Last lines:\n" + tail) if tail else None) if x),
                data={"document": doc["name"], "command_id": result["command_id"], "status": status,
                      "status_details": details, "failed_step": failing["name"] if failing else None, "rc": rc})


def marked_json(texts) -> dict:
    """The ``PAI-IMAGE-MANIFEST {...}`` and ``PAI-IMAGE-BUILDER {...}`` lines that PAI's image documents print."""
    found = {"manifest": {}, "builder": {}, "manifest_text": ""}
    for text in texts:
        for line in str(text or "").splitlines():
            match = MARKED_JSON_RE.search(line)
            if not match:
                continue
            try:
                value = json.loads(match.group(2))
            except ValueError:
                continue
            if isinstance(value, dict):
                kind = match.group(1).lower()
                found[kind] = {**found[kind], **value}
                if kind == "manifest":
                    found["manifest_text"] = match.group(2)
    return found


def _pick(doc: dict, *paths: str) -> str | None:
    for path in paths:
        value = doc
        for key in path.split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
            text = str(value).strip()
            if SAFE_FACT_RE.match(text):
                return text
    return None


def image_facts(manifest: dict, builder: dict, pins: dict) -> dict:
    """What the image holds: from the builder's manifest first, else the pins of the deployed setup document."""
    def pin(*keys):
        for key in keys:
            value = pins.get(key)
            if value and SAFE_FACT_RE.match(value):
                return value
        return None

    both = (manifest, builder)
    facts = {
        "isaac_sim": _pick(manifest, "isaac_sim.version", "versions.isaac_sim", "isaacsim.version")
        or pin("ISAAC_SIM_VERSION"),
        "isaac_lab": _pick(manifest, "isaac_lab.version", "versions.isaac_lab", "isaaclab.version")
        or pin("ISAAC_LAB_VERSION", "ISAAC_LAB_TAG", "ISAAC_LAB_REF"),
        "isaac_lab_commit": _pick(manifest, "isaac_lab.commit", "versions.isaac_lab_commit") or pin("ISAAC_LAB_COMMIT"),
        "driver": next((v for d in both if (v := _pick(d, "nvidia.driver_version", "gpu.driver", "driver"))), None),
        "driver_min": next((v for d in both if (v := _pick(d, "nvidia.minimum_major", "gpu.min_major", "driver_min"))),
                           None) or pin("DRIVER_MIN_MAJOR"),
        "kernel": next((v for d in both if (v := _pick(d, "os.kernel", "kernel.running", "kernel"))), None),
        "edh_version": next((v for d in both if (v := _pick(d, "edh.version", "edh_version"))), None),
    }
    return {k: v for k, v in facts.items() if v}


def image_tags(plan: dict, facts: dict, command_id: str | None, manifest_text: str) -> dict:
    """Tags of the AMI (the snapshots get the same tags without pai:validated). Never an edh: key."""
    versions = plan["versions"]
    tags = {
        "Name": plan["image_name"],
        "Project": PROJECT,
        "Component": COMPONENT,
        "pai:protected": "true",
        "pai:stack": plan["recipe"],
        "pai:recipe": plan["recipe"],
        "pai:recipe-version": versions["RECIPE_VERSION"],
        "pai:base-os": BASE_OS,
        "pai:arch": BASE_ARCH,
        "pai:base-ami": plan["base_ami"] if AMI_RE.match(str(plan.get("base_ami") or "")) else None,
        "pai:builder": "edh-desktop",
        "pai:builder-type": plan["instance_type"],
        "pai:desktop-release": plan.get("release"),
        "pai:setup-revision": plan.get("setup_revision"),
        "pai:isaac-sim": facts.get("isaac_sim"),
        "pai:isaac-lab": facts.get("isaac_lab"),
        "pai:isaac-lab-commit": facts.get("isaac_lab_commit"),
        "pai:driver": facts.get("driver"),
        "pai:driver-min": facts.get("driver_min"),
        "pai:driver-source": "edh-bootstrap",
        "pai:kernel": facts.get("kernel"),
        "pai:edh-version": facts.get("edh_version") or plan.get("edh_version") or versions["EDH_VERSION"],
        "pai:bake-run": plan["run_id"],
        "pai:bake-command-id": command_id,
        "pai:manifest-sha256": hashlib.sha256(manifest_text.encode()).hexdigest() if manifest_text else None,
        "pai:validated": "false",
    }
    return {k: str(v) for k, v in tags.items() if v not in (None, "")}


def static_image_tags(plan: dict) -> dict:
    """The tags known before the bake runs (CreateImage's permission check sends them)."""
    return image_tags(plan, {}, None, "")


# ---------------------------------------------------------------------------
# bake: plan (read-only)
# ---------------------------------------------------------------------------

def _check_builder_type(ec2, instance_type: str, region: str) -> dict:
    """A single-GPU NVIDIA x86_64 type that the Region offers (EC2, the caller's credentials)."""
    try:
        items = ec2.describe_instance_types(InstanceTypes=[instance_type]).get("InstanceTypes") or []
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("InvalidInstanceType", "InvalidParameterValue"):
            items = []
        else:
            raise
    if not items:
        raise Exit(EXIT_USAGE, f"{instance_type} is not an EC2 instance type in {region}")
    item = items[0]
    gpus = (item.get("GpuInfo") or {}).get("Gpus") or []
    count = sum(int(g.get("Count") or 0) for g in gpus)
    nvidia = bool(gpus) and all(g.get("Manufacturer") == "NVIDIA" for g in gpus)
    arches = (item.get("ProcessorInfo") or {}).get("SupportedArchitectures") or []
    if not nvidia or count != 1 or BASE_ARCH not in arches:
        raise Exit(EXIT_USAGE, f"{instance_type} is not a single-GPU NVIDIA {BASE_ARCH} instance type; the builder needs "
                               "one NVIDIA GPU, for which EDH installs its driver (for example g6e.4xlarge)")
    offered = ec2.describe_instance_type_offerings(
        LocationType="region", Filters=[{"Name": "instance-type", "Values": [instance_type]}]
    ).get("InstanceTypeOfferings") or []
    if not offered:
        raise Exit(EXIT_USAGE, f"{instance_type} is not offered in {region}; pass another --instance-type")
    gpu = gpus[0]
    return {"gpu": f"1 x {gpu.get('Manufacturer')} {gpu.get('Name')}".strip(),
            "vcpus": (item.get("VCpuInfo") or {}).get("DefaultVCpus")}


def _check_base_image(inv, ec2, ami_id) -> None:
    """Refuse a stack whose image is a PAI image (bake only on EDH's base); warn when the OS cannot be read."""
    if not AMI_RE.match(str(ami_id or "")):
        inv.warn(f"the stack's image {ami_id!r} is not an AMI id that the CLI can check; EDH resolves it")
        return
    try:
        images = ec2.describe_images(ImageIds=[ami_id]).get("Images") or []
    except Exception as exc:  # noqa: BLE001
        if client_error_code(exc) in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable", *DENIED_CODES):
            images = []
        else:
            raise
    if not images:
        inv.warn(f"could not read the stack's image {ami_id} in this account and Region; EDH checks it")
        return
    image = images[0]
    tags = tag_dict(image.get("Tags"))
    if "pai:stack" in tags:
        raise Exit(EXIT_USAGE, f"the stack's image {ami_id} is a PAI image ({tags['pai:stack']}); a bake starts from "
                               "EDH's own Ubuntu 24.04 base, never from an earlier PAI image",
                   hint="Leave out --stack to bake on EDH's own Ubuntu 24.04 x86_64 stack.")
    if image.get("Architecture") not in (None, BASE_ARCH):
        raise Exit(EXIT_USAGE, f"the stack's image {ami_id} is {image.get('Architecture')}, not {BASE_ARCH}")
    text = f"{image.get('Name') or ''} {image.get('Description') or ''}".lower()
    if UBUNTU_RELEASE not in text and "noble" not in text:
        inv.warn(f"could not confirm from its name that {ami_id} is Ubuntu {UBUNTU_RELEASE}")


def _parse_addons(text: str) -> list:
    names = [a.strip() for a in str(text or "").split(",") if a.strip()]
    if not ADDONS_RE.match(",".join(names)):
        raise Exit(EXIT_USAGE, f"invalid --addons {text!r}: a comma list such as tools,ros2")
    refused = [a for a in names if a in PER_USER_ADDONS]
    if refused:
        raise Exit(EXIT_USAGE, f"add-on {refused[0]} fills one user's own storage, which generalization removes; it "
                               "is not baked into images", hint="Users add it on their desktop: pai edh desktop install "
                                                                f"<desktop> --addons {refused[0]}")
    return list(dict.fromkeys(names))


def _price(inv, session, instance_type: str):
    try:
        from pai.edh import pricing
        return pricing.quote(instance_type, session.region_name, inv.settings, session=session)
    except Exception:  # noqa: BLE001 - a price is advisory
        return None


def _edh_version(inv, ssm, cluster_id: str) -> str | None:
    """EDH's release: edh.version (pai edh init), else EDH's own record in SSM (read only)."""
    configured = getattr(inv.settings, "edh_version", None)
    if configured:
        return str(configured)
    try:
        value = ssm.get_parameter(Name=f"/edh/{cluster_id}/configuration/Version")["Parameter"]["Value"]
    except Exception:  # noqa: BLE001 - informational only
        return None
    return value if EDH_RELEASE_RE.match(str(value)) else None


def plan_bake(inv: BakeInvocation, recipe, project, stack, instance_type, disk, addons, timeout_text,
              boot_timeout_text) -> dict:
    """Every check and read of a bake, without creating anything."""
    from pai.edh.config import CLUSTER_ID_RE

    timeout_seconds = parse_duration(timeout_text, "--timeout")
    if not 1800 <= timeout_seconds <= 12 * 3600:
        raise Exit(EXIT_USAGE, "--timeout must be between 30m and 12h")
    boot_seconds = parse_duration(boot_timeout_text, "--boot-timeout")
    if not 900 <= boot_seconds <= 3 * 3600:
        raise Exit(EXIT_USAGE, "--boot-timeout must be between 15m and 3h")
    recipe_dir, versions = load_recipe(recipe)
    instance_type = instance_type or versions["BUILDER_INSTANCE_TYPE"]
    if not INSTANCE_TYPE_RE.match(instance_type):
        raise Exit(EXIT_USAGE, f"invalid --instance-type {instance_type!r}")
    disk_gb = int(disk or versions["BUILDER_DISK_GB"])
    addon_names = _parse_addons(versions.get("ADDONS", "") if addons is None else addons)
    settings = inv.settings
    project = project or getattr(settings, "image_bake_project", None)
    if project is not None and not EDH_PROJECT_RE.match(project):
        raise Exit(EXIT_USAGE, f"invalid EDH project name {project!r}")
    cluster_id = str(getattr(settings, "cluster_id", "") or "")
    if not cluster_id:
        raise Exit(EXIT_USAGE, "the EDH cluster id is not set",
                   hint="Run `pai edh login` (it remembers the cluster), pass --cluster-id or set PAI_EDH_CLUSTER.")
    if not CLUSTER_ID_RE.fullmatch(cluster_id):
        raise Exit(EXIT_USAGE, f"invalid EDH cluster id {cluster_id!r}")

    # AWS: the caller's own identity in EDH's Region, and PAI's deployed documents.
    session = inv.aws()
    region = session.region_name
    identity = session.client("sts").get_caller_identity()
    if INSTANCE_SESSION_RE.search(str(identity.get("Arn") or "")):
        raise Exit(EXIT_AUTH, "these AWS credentials are an EC2 instance's role (for example the shared role of an "
                              "EDH desktop), not your own identity",
                   hint="Sign in with your own AWS identity, for example `aws sso login --profile <profile>`, and "
                        "run the bake from your computer.")
    ssm, ec2 = session.client("ssm"), session.client("ec2")
    software = read_desktop_software(ssm, cluster_id)
    keys = [DOC_PREPARE, DOC_SETUP, *[f"addon-{a}" for a in addon_names], DOC_GENERALIZE]
    documents = {}
    for key in keys:
        name = document_name(software, key)
        if name is None:
            what = "the image documents" if key.startswith("image-") else f"the {key} document"
            raise Exit(EXIT_NOT_FOUND, f"{DESKTOP_SOFTWARE_PARAMETER} lists no {key} document: {what} of PAI are "
                                       "not deployed", hint=NOT_DEPLOYED_HINT)
        documents[key] = read_document(ssm, key, name)
    # The image-bake project: --project or edh.imageBakeProject, else the one the deployed documents accept.
    deployed = {d["bake_project"] for d in documents.values() if d.get("bake_project")}
    if isinstance(software.get("image_bake_project"), str) and EDH_PROJECT_RE.match(software["image_bake_project"]):
        deployed.add(software["image_bake_project"])
    project = project or (deployed.pop() if len(deployed) == 1 else None) or DEFAULT_BAKE_PROJECT
    check_documents_for_a_bake_desktop(documents, project)
    log_group = software.get("log_group") or None
    edh_version = _edh_version(inv, ssm, cluster_id)
    if edh_version and not edh_version.startswith(versions["EDH_VERSION"].rsplit(".", 1)[0] + "."):
        inv.warn(f"EDH reports release {edh_version}; recipe {recipe} is built and tested for EDH "
                 f"{versions['EDH_VERSION']}")

    # The builder's size: EC2 first (authoritative), then EDH's catalog of the bake project.
    hardware = _check_builder_type(ec2, instance_type, region)
    stacks = user_stacks(inv)
    edh_user = inv.user
    base = choose_base_stack(stacks, stack, project, instance_type, disk_gb)
    _check_base_image(inv, ec2, base.get("ami_id"))
    desktops = _edh_call(lambda: _desktop_module().list_desktops(inv), "list")
    linux = [d for d in desktops.values() if (d.get("os_family") or "linux") == "linux"]
    if len(linux) >= LINUX_DESKTOP_LIMIT:
        raise Exit(EXIT_CONFLICT, f"you already have {len(linux)} Linux desktops, EDH's limit (stopped ones count too); "
                                  "the builder needs one more", hint="Delete one you no longer need: pai edh desktop "
                                                                     "delete NAME")
    price = _price(inv, session, instance_type)

    stamp = _now()
    run_id = f"bake-{stamp:%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    builder_name = f"{BUILDER_NAME_PREFIX}{stamp:%y%m%d%H%M}{secrets.token_hex(2)}"
    window_minutes = (boot_seconds + timeout_seconds) // 60 + WINDOW_MARGIN_MINUTES
    schedule, hold_until = bake_window(settings, window_minutes)
    setup_doc = documents[DOC_SETUP]
    release = software.get("release")
    plan = {
        "recipe": recipe,
        "recipe_dir": str(recipe_dir),
        "versions": versions,
        "cluster_id": cluster_id,
        "region": region,
        "account": identity.get("Account"),
        "edh_user": edh_user,
        "edh_version": edh_version,
        "project": project,
        "stack": {"id": base["id"], "name": base["name"], "ami_id": base.get("ami_id")},
        "base_ami": base.get("ami_id"),
        "instance_type": instance_type,
        "hardware": hardware,
        "disk_gb": disk_gb,
        "builder_name": builder_name,
        "run_id": run_id,
        "image_name": f"{recipe}-{versions['RECIPE_VERSION']}-{stamp:%Y%m%d%H%M}",
        "documents": documents,
        "release": str(release) if isinstance(release, (int, str)) and str(release).isdigit() else None,
        "setup_revision": str(software.get("setup_revision") or "") or None,
        "log_group": log_group,
        "pins": setup_doc["pins"],
        "stages": versions["SETUP_STAGES"],
        "addons": addon_names,
        "timeout_seconds": timeout_seconds,
        "boot_timeout_seconds": boot_seconds,
        "window_minutes": window_minutes,
        "schedule": schedule,
        "hold_until": hold_until,
        "price": price.view() if price is not None else None,
        "price_usd": float(price.usd) if price is not None else None,
    }
    if plan["setup_revision"] and not SAFE_FACT_RE.match(plan["setup_revision"]):
        plan["setup_revision"] = None
    plan["edh_create"] = {
        "session_name": builder_name, "instance_type": instance_type, "software_stack_id": str(base["id"]),
        "project": project, "session_type": "console", "hibernate": "false", "tenancy": "default",
        "nested_virtualization": "false", "spot": "false", "subnet_id": "auto", "disk_size": str(disk_gb),
    }
    # The parameters are checked once, here, against what each deployed document declares.
    plan["parameters"] = {key: document_parameters(inv, documents[key], wanted_parameters(plan, key)) for key in keys}
    plan["send_commands"] = [{"key": key, "request": command_request(
        documents[key], "<builder instance id>", plan["parameters"][key], f"pai edh image bake {run_id} {key}",
        log_group)} for key in keys]
    return plan


def document_run_id(run_id: str, key: str) -> str:
    """The RunId of one document of a bake: ``<bake run id>-<document>``. A run id belongs to one document on the
    desktop (a second document with the same id is refused), so each document of the bake gets its own."""
    suffix = {DOC_PREPARE: "prep", DOC_SETUP: "setup", DOC_GENERALIZE: "gen"}.get(key)
    if suffix is None and key.startswith("addon-"):
        suffix = "a-" + key[len("addon-"):]
    return f"{run_id}-{suffix or key}"


def wanted_parameters(plan: dict, key: str) -> dict:
    """Values for the PAI documents. The setup runs exactly as `pai edh desktop install` (Mode install)."""
    run_id = document_run_id(plan["run_id"], key)
    if key == DOC_SETUP:
        return {"RunId": run_id, "Stages": plan["stages"], "Mode": "install", "Smoke": "no", "AcceptEula": "no"}
    if key.startswith("addon-"):
        return {"RunId": run_id, "Mode": "install"}
    return {"RunId": run_id}


def plan_lines(plan: dict, execute: bool) -> list:
    versions, pins, docs = plan["versions"], plan["pins"], plan["documents"]
    software = ", ".join(x for x in (
        f"Isaac Sim {pins['ISAAC_SIM_VERSION']}" if pins.get("ISAAC_SIM_VERSION") else "",
        f"Isaac Lab {pins.get('ISAAC_LAB_VERSION') or pins.get('ISAAC_LAB_TAG')}"
        if pins.get("ISAAC_LAB_VERSION") or pins.get("ISAAC_LAB_TAG") else "") if x)
    release = f"release {plan['release']}" if plan["release"] else "release ?"
    revision = f", revision {plan['setup_revision']}" if plan["setup_revision"] else ""
    lines = [
        f"pai edh image bake{'' if execute else ' (dry run: nothing is created; add --execute to bake)'}",
        f"  image     {plan['recipe']} {versions['RECIPE_VERSION']} -> private AMI {plan['image_name']}; tags "
        f"pai:stack={plan['recipe']}, pai:protected=true, pai:validated=false, no edh: keys",
        f"  builder   EDH desktop {plan['builder_name']}: {plan['instance_type']} ({plan['hardware']['gpu']}), "
        f"{plan['disk_gb']} GiB, stack {plan['stack']['name']!r} (id {plan['stack']['id']}), project "
        f"{plan['project']}, owner {plan['edh_user']}",
        "  driver    EDH's bootstrap installs the cluster's NVIDIA GRID driver on the builder; PAI never installs, "
        "upgrades or replaces it and never changes the kernel",
        f"  software  PAI desktop setup {release}{revision}: stages {plan['stages']}"
        + (f"; {software}" if software else "") + (f"; add-ons {', '.join(plan['addons'])}" if plan["addons"] else ""),
        "  documents " + ", ".join(f"{d['name']}" for d in docs.values()) + " ($DEFAULT)",
        f"  logs      CloudWatch Logs {plan['log_group']}" if plan["log_group"] else
        "  logs      SSM command output only (the settings name no log group)",
        f"  hold      EDH keeps the builder up until {plan['hold_until']}, then stops it once idle",
        f"  aws       your own credentials in {plan['region']} (account {plan['account']}): SSM Run Command of "
        "these documents on the builder only, then EC2 CreateImage",
    ]
    if plan["price_usd"]:
        usd = plan["price_usd"]
        lines.append(f"  cost      about ${usd * TYPICAL_BAKE_HOURS:,.0f} for a typical bake ({plan['instance_type']} "
                     f"at ${usd:,.2f}/h, about {TYPICAL_BAKE_HOURS:g} h); billed until the builder is deleted")
    steps = [
        f"create the builder desktop through EDH (project {plan['project']})",
        f"wait for EDH's bootstrap: NVIDIA driver, DCV, sign-in (up to {plan['boot_timeout_seconds'] // 60} min)",
        *(f"run {key} through SSM Run Command" + (" (Mode install, the same stages as `pai edh desktop install`)"
                                                  if key == DOC_SETUP else "") for key in docs),
        "stop the builder through EDH; create the AMI with your AWS credentials and wait until it is available",
        "delete the builder desktop through EDH",
    ]
    lines.append("Steps:")
    lines += [f"  {i}. {step}" for i, step in enumerate(steps, 1)]
    lines.append(f"Time limit for the PAI documents: {plan['timeout_seconds'] // 60} min (--timeout); typical bake "
                 "1.5 to 3 h.")
    lines.append("Then (an EDH admin): pai edh admin stack create --from-image <ami-id>")
    return lines


def plan_data(plan: dict) -> dict:
    keys = ("recipe", "cluster_id", "region", "account", "edh_user", "edh_version", "project", "stack", "base_ami",
            "instance_type", "hardware", "disk_gb", "builder_name", "run_id", "image_name", "release",
            "setup_revision", "log_group", "stages", "addons", "timeout_seconds", "boot_timeout_seconds",
            "hold_until", "schedule", "price", "edh_create", "send_commands")
    data = {k: plan.get(k) for k in keys}
    data["recipe_version"] = plan["versions"]["RECIPE_VERSION"]
    data["documents"] = {k: {"name": d["name"], "version": d["version"]} for k, d in plan["documents"].items()}
    data["pins"] = {k: v for k, v in sorted(plan["pins"].items()) if k.startswith(("ISAAC", "DRIVER", "UV", "NVIDIA"))}
    data["image_tags"] = static_image_tags(plan)
    return data


# ---------------------------------------------------------------------------
# bake: execution
# ---------------------------------------------------------------------------

def _list(inv, uuid=None) -> dict:
    return _edh_call(lambda: _desktop_module().list_desktops(inv, uuid=uuid), "list")


def create_builder(inv: BakeInvocation, plan: dict) -> dict:
    """POST the builder desktop (never retried: EDH has no idempotency key) and find its record."""
    from pai.edh.client import EdhError

    cmd_desktop = _desktop_module()
    name = plan["builder_name"]
    before = _list(inv)
    if any(d.get("session_name") == name for d in before.values()):
        raise Exit(EXIT_CONFLICT, f"you already have a desktop named {name}")
    outcome_unknown = False
    try:
        inv.client.request("POST", cmd_desktop.P_CREATE, form=plan["edh_create"])
    except EdhError as exc:
        if getattr(exc, "status", None):
            mapped = _exit_from(cmd_desktop.exit_from_edh(exc, stage="create"))
            if cmd_desktop.is_capacity_error(exc):
                mapped.code = EXIT_EDH
                mapped.hint = (f"AWS has no {plan['instance_type']} capacity right now. Retry later, or pass another "
                               "single-GPU --instance-type that the stack allows.")
            raise mapped
        outcome_unknown = True   # no answer: look the desktop up instead of posting again
        inv.warn(f"no answer from EDH to the create request ({cmd_desktop.edh_message(exc)}); looking the builder up")
    for attempt in range(UUID_LOOKUP_ATTEMPTS):
        after = _list(inv)
        new = [d for u, d in after.items() if u not in before and d.get("session_name") == name]
        if new:
            return new[0]
        if attempt + 1 < UUID_LOOKUP_ATTEMPTS:
            _sleep(UUID_LOOKUP_DELAY)
    raise Exit(EXIT_EDH, ("the create outcome is unknown" if outcome_unknown else "EDH accepted the create") +
               f", but the builder {name} did not appear in your desktop list",
               hint=f"Check `pai edh desktop list` in a minute and delete {name} if it is there: "
                    f"pai edh desktop delete {name} --yes", stage="lookup")


def set_schedule(inv, uuid: str, schedule: dict, what: str) -> bool:
    from pai.edh.client import EdhError

    try:
        inv.client.request("PUT", _desktop_module().P_SCHEDULE,
                           form={"session_uuid": uuid, "schedule": json.dumps(schedule)})
        return True
    except EdhError as exc:
        inv.warn(f"could not set the builder's schedule ({what}): {_desktop_module().edh_message(exc)}")
        return False


def wait_builder(inv: BakeInvocation, plan: dict, uuid: str) -> dict:
    """Wait until EDH reports the builder running with an instance and an online SSM Agent: EDH's bootstrap
    (driver, DCV, sign-in) has finished. Polls the owner-scoped desktop list."""
    name, timeout = plan["builder_name"], plan["boot_timeout_seconds"]
    started, last, seen_starting = _monotonic(), None, False
    while True:
        raw = _list(inv, uuid=uuid).get(uuid)
        if raw is None:
            raise Exit(EXIT_EDH, f"EDH no longer lists the builder {name}",
                       hint="EDH may have failed to launch it (capacity, quota or the stack's profile); see the EDH "
                            "portal.", stage="bootstrap")
        state, instance_id = raw.get("session_state"), str(raw.get("instance_id") or "")
        ping = raw.get("ssm_ping_status")
        checkpoint = clean_remote(raw.get("last_checkpoint") or raw.get("last_event_type") or "", 60)
        view = (state, bool(INSTANCE_ID_RE.match(instance_id)), ping, checkpoint)
        if view != last:
            inv.note(f"  builder {name}: {state or '?'}" + (f", instance {instance_id}" if view[1] else "")
                     + (f", SSM {ping}" if ping else "") + (f", EDH checkpoint {checkpoint}" if checkpoint else "")
                     + f"  [{_minutes(_monotonic() - started)}]")
            last = view
        if state == "running" and view[1] and ping == "Online":
            return raw
        if state == "error":
            raise Exit(EXIT_EDH, f"EDH reports the builder {name} in state error",
                       hint="EDH's bootstrap failed on the builder. PAI does not work around EDH's bootstrap: check "
                            "the desktop in the EDH portal and EDH's bootstrap logs.", stage="bootstrap")
        if state in ("pending", "placing"):
            seen_starting = True
        if state in ("stopped", "stopping") and seen_starting:
            raise Exit(EXIT_EDH, f"the builder {name} went back to {state} while starting; AWS capacity may be short",
                       hint="Bake again later, or with another single-GPU --instance-type.", stage="bootstrap")
        waited = _monotonic() - started
        if waited >= timeout:
            raise Exit(EXIT_TIMEOUT, f"EDH's bootstrap did not finish on the builder {name} within {timeout // 60} min "
                                     f"(state {state}, checkpoint {checkpoint or '?'})",
                       hint="EDH installs its NVIDIA driver in this phase. PAI does not work around EDH's bootstrap: "
                            "check the builder in the EDH portal; --boot-timeout allows more time.", stage="bootstrap")
        _sleep(max(1, min(BOOT_POLL_SECONDS, timeout - waited)))


def verify_builder(inv, ec2, plan: dict, raw: dict) -> dict:
    """Check, with the caller's AWS credentials, that the instance is the new desktop: EDH's tags name this cluster,
    the bake project, this user and this desktop. Nothing is sent to an instance that fails a check."""
    instance_id = raw["instance_id"]
    reservations = ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations") or []
    instances = [i for r in reservations for i in r.get("Instances") or []]
    if not instances:
        raise Exit(EXIT_NOT_FOUND, f"instance {instance_id} of the builder is not visible to your AWS credentials",
                   hint="Use AWS credentials of EDH's account, in EDH's Region (edh.region).", stage="verify")
    instance = instances[0]
    tags = tag_dict(instance.get("Tags"))
    expected = {"edh:ClusterId": plan["cluster_id"], "edh:NodeType": "dcv_node", "edh:JobOwner": plan["edh_user"],
                "edh:JobProject": plan["project"], "edh:DCVSessionUUID": raw.get("session_uuid")}
    problems = [f"{key} is {tags.get(key)!r}, expected {value!r}" for key, value in expected.items()
                if tags.get(key) != value]
    if instance.get("Architecture") not in (None, BASE_ARCH):
        problems.append(f"architecture {instance.get('Architecture')}")
    if instance.get("InstanceType") not in (None, plan["instance_type"]):
        problems.append(f"instance type {instance.get('InstanceType')}")
    if problems:
        raise Exit(EXIT_EDH, f"instance {instance_id} does not look like your new builder desktop: " + "; ".join(problems),
                   hint="Nothing was sent to it. A desktop that EDH takes from a VDI pool keeps the pool's tags: bake on "
                        "a stack without a pool.", stage="verify")
    if (instance.get("MetadataOptions") or {}).get("InstanceMetadataTags") not in (None, "enabled"):
        inv.warn("the builder does not expose its tags in instance metadata; PAI's documents read EDH's tags there")
    return instance


def check_image_permission(ec2, plan: dict, instance_id: str) -> None:
    """EC2's dry run of CreateImage with the image's tags: refuse before the long work when it would fail."""
    try:
        ec2.create_image(InstanceId=instance_id, Name=plan["image_name"], NoReboot=True, DryRun=True,
                         TagSpecifications=_tag_specifications(static_image_tags(plan)))
    except Exception as exc:  # noqa: BLE001
        code = client_error_code(exc)
        if code == "DryRunOperation":
            return
        if code in DENIED_CODES:
            raise Exit(EXIT_AUTH, "your AWS identity may not create an image of the builder (EC2 CreateImage with "
                                  "PAI's tags)", hint=POLICY_HINT, stage="permission")
        raise
    raise Exit(EXIT_EDH, "EC2 did not answer the CreateImage dry run as expected", stage="permission")


def _tag_specifications(tags: dict) -> list:
    snapshot_tags = {k: v for k, v in tags.items() if k != "pai:validated"}
    return [{"ResourceType": "image", "Tags": tag_list(tags)}, {"ResourceType": "snapshot", "Tags": tag_list(snapshot_tags)}]


def run_document(inv, ssm, plan: dict, key: str, instance_id: str, deadline: float) -> dict:
    """Send one PAI document to the builder, follow it, and return its result with the outputs of its steps."""
    doc = plan["documents"][key]
    request = command_request(doc, instance_id, plan["parameters"][key], f"pai edh image bake {plan['run_id']} {key}",
                              plan["log_group"])
    try:
        command_id = ssm.send_command(**request)["Command"]["CommandId"]
    except Exception as exc:  # noqa: BLE001
        code = client_error_code(exc)
        if code in DENIED_CODES:
            raise Exit(EXIT_AUTH, f"your AWS identity may not run {doc['name']} on the builder", hint=POLICY_HINT,
                       stage=key)
        if code == "InvalidInstanceId":
            raise Exit(EXIT_CONFLICT, f"the builder {instance_id} cannot take SSM commands right now (agent offline)",
                       hint="Check the builder's egress to the SSM endpoints (NAT or VPC endpoints).", stage=key)
        raise
    inv.note(f"{key}: SSM command {command_id}")
    result = watch_command(inv, ssm, command_id, instance_id, key, deadline)
    names = [p["name"] for p in result["plugins"]]
    wanted = names if key != DOC_SETUP else [n for n in names if n.endswith(("verify", "finish"))]
    if result["status"] != "Success":
        failing = next((p["name"] for p in result["plugins"] if p["status"] in FAILED_PLUGIN_STATES), None)
        output = plugin_output(ssm, command_id, instance_id, failing) if failing else ""
        raise command_failure(result, doc, output, plan["log_group"], instance_id)
    result["outputs"] = {n: plugin_output(ssm, command_id, instance_id, n) for n in wanted if n}
    result["document"] = doc["name"]
    result["key"] = key
    return result


def stop_builder(inv, ec2, plan: dict, uuid: str, instance_id: str) -> None:
    """Switch the builder to on-demand (EDH must not start it again), stop it through EDH, wait for EC2."""
    set_schedule(inv, uuid, ON_DEMAND_SCHEDULE, "on-demand before the capture")
    _edh_call(lambda: inv.client.request("PUT", _desktop_module().P_STOP, form={"session_uuid": uuid}), "stop")
    ec2.get_waiter("instance_stopped").wait(InstanceIds=[instance_id], WaiterConfig=dict(STOP_WAIT))


def request_image(inv, ec2, plan: dict, instance_id: str, tags: dict) -> str:
    """EC2 CreateImage of the stopped builder (private by default; the tags go on the AMI and its snapshots)."""
    image_id = ec2.create_image(
        InstanceId=instance_id, Name=plan["image_name"], NoReboot=True,
        Description=(f"PAI {plan['recipe']} {plan['versions']['RECIPE_VERSION']}, baked on an EDH desktop from EDH's "
                     f"Ubuntu 24.04 x86_64 stack; NVIDIA driver from EDH's bootstrap")[:255],
        TagSpecifications=_tag_specifications(tags),
    )["ImageId"]
    inv.note(f"AMI {image_id} is being created; this can take a while")
    return image_id


def wait_image(inv, ec2, image_id: str) -> None:
    """Wait until the AMI is available, then check that it is private."""
    ec2.get_waiter("image_available").wait(ImageIds=[image_id], WaiterConfig=dict(IMAGE_WAIT))
    images = ec2.describe_images(ImageIds=[image_id]).get("Images") or []
    if not images or images[0].get("State") != "available":
        raise Exit(EXIT_EDH, f"AMI {image_id} did not become available", stage="image")
    if images[0].get("Public"):
        inv.warn(f"AMI {image_id} is public; PAI images must be private. Remove the public launch permission: aws ec2 "
                 f"modify-image-attribute --image-id {image_id} --launch-permission 'Remove=[{{Group=all}}]'")


def delete_builder(inv, plan: dict, uuid: str) -> bool:
    from pai.edh.client import EdhError

    try:
        inv.client.request("DELETE", _desktop_module().P_DELETE, form={"session_uuid": uuid})
        return True
    except EdhError as exc:
        inv.warn(f"could not delete the builder {plan['builder_name']}: {_desktop_module().edh_message(exc)}. Delete "
                 f"it with `pai edh desktop delete {plan['builder_name']} --yes`; until then EDH bills it, and after "
                 f"{plan['hold_until']} EDH stops it once idle")
        return False


def execute_bake(inv: BakeInvocation, plan: dict, keep_builder_on_failure: bool) -> dict:
    session = inv.aws()
    ssm, ec2 = _ssm_client(session), session.client("ec2")
    name = plan["builder_name"]
    uuid = instance_id = image_id = None
    results = []
    started = _monotonic()
    try:
        plan["schedule"], plan["hold_until"] = bake_window(inv.settings, plan["window_minutes"])
        raw = create_builder(inv, plan)
        uuid = raw["session_uuid"]
        inv.note(f"builder desktop {name} created ({uuid}); EDH holds it until {plan['hold_until']}")
        set_schedule(inv, uuid, plan["schedule"], "the bake window")
        raw = wait_builder(inv, plan, uuid)
        instance_id = raw["instance_id"]
        verify_builder(inv, ec2, plan, raw)
        check_image_permission(ec2, plan, instance_id)
        deadline = _monotonic() + plan["timeout_seconds"]
        for key in plan["documents"]:
            results.append(run_document(inv, ssm, plan, key, instance_id, deadline))
        found = marked_json(text for result in results for text in result["outputs"].values())
        facts = image_facts(found["manifest"], found["builder"], plan["pins"])
        if not found["manifest"]:
            inv.warn("the image documents printed no PAI-IMAGE-MANIFEST line; the AMI's driver and kernel tags stay "
                     "empty")
        generalize = results[-1]
        tags = image_tags(plan, facts, generalize["command_id"], found["manifest_text"])
        inv.note(f"stopping the builder {name} through EDH and creating the AMI")
        stop_builder(inv, ec2, plan, uuid, instance_id)
        image_id = request_image(inv, ec2, plan, instance_id, tags)
        wait_image(inv, ec2, image_id)
    except BaseException as exc:
        if image_id:
            inv.warn(f"AMI {image_id} may still be in creation (aws ec2 describe-images --image-ids {image_id}); the "
                     f"builder {name} stays stopped. Delete it once the AMI is available: "
                     f"pai edh desktop delete {name} --yes")
        elif uuid and keep_builder_on_failure:
            inv.warn(f"builder {name} kept for debugging (EDH holds it until {plan['hold_until']}, then stops it once "
                     f"idle): pai edh desktop install {name} --status; delete it with "
                     f"`pai edh desktop delete {name} --yes`")
        elif uuid:
            if delete_builder(inv, plan, uuid):
                inv.note(f"deleted the builder {name}")
        if isinstance(exc, KeyboardInterrupt):
            raise Exit(EXIT_ABORTED, "interrupted; the bake was stopped")
        raise
    deleted = delete_builder(inv, plan, uuid)
    return {
        "ami_id": image_id,
        "image_name": plan["image_name"],
        "builder": {"name": name, "uuid": uuid, "instance_id": instance_id, "deleted": deleted},
        "commands": [{"key": r["key"], "document": r["document"], "command_id": r["command_id"], "status": r["status"]}
                     for r in results],
        "facts": facts,
        "tags": tags,
        "duration_seconds": int(_monotonic() - started),
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@click.group(name="image")
def image():
    """Desktop images: bake on a temporary EDH desktop, list and show PAI-baked AMIs.

    \b
    pai edh image bake [--execute]        bake a PAI image (dry run without --execute)
    pai edh image list [--builders]       PAI images and their version-catalog slot; leftover builders
    pai edh image show AMI_ID [--manifest]
    """


def register(group: click.Group) -> None:
    """Add `image` to the `pai edh` group."""
    group.add_command(image)


@image.command("bake")
@click.option("--recipe", default=DEFAULT_RECIPE, show_default=True,
              help="Image recipe: edh-on-aws/images/<recipe>/versions.env.")
@click.option("--project", default=None,
              help=f"EDH project of the builder desktop (default edh.imageBakeProject, else {DEFAULT_BAKE_PROJECT}).")
@click.option("--stack", default=None,
              help="Software stack id or exact name of the builder (default: EDH's own Ubuntu 24.04 x86_64 stack).")
@click.option("--instance-type", default=None,
              help="Single-GPU NVIDIA instance type of the builder (default: the recipe's BUILDER_INSTANCE_TYPE).")
@click.option("--disk", type=click.IntRange(100, 2000), default=None,
              help="Root volume in GiB; it becomes the smallest root volume of desktops made from the image "
                   "(default: the recipe's BUILDER_DISK_GB).")
@click.option("--addons", default=None, help="Comma list of PAI add-ons to bake in (default: the recipe's ADDONS).")
@click.option("--timeout", "timeout_text", default=DEFAULT_BAKE_TIMEOUT, show_default=True,
              help="Time limit for PAI's documents on the builder (30m-12h).")
@click.option("--boot-timeout", "boot_timeout_text", default=DEFAULT_BOOT_TIMEOUT, show_default=True,
              help="Time limit for EDH's bootstrap of the builder (15m-3h).")
@click.option("--keep-builder-on-failure", is_flag=True,
              help="Keep a failed builder for debugging (EDH stops it once idle after the bake window).")
@click.option("--execute", is_flag=True, help="Bake. Without it the command is a dry run.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation (required without a terminal or with --json).")
@json_option
@click.pass_context
def bake_cmd(ctx, recipe, project, stack, instance_type, disk, addons, timeout_text, boot_timeout_text,
             keep_builder_on_failure, execute, yes, as_json):
    """Bake a PAI desktop image on a temporary EDH desktop (a dry run unless --execute is given).

    EDH creates the builder on its own Ubuntu 24.04 x86_64 stack and its bootstrap installs the cluster's NVIDIA
    GRID driver; PAI never installs a driver. PAI's SSM documents (image-prepare, setup, add-ons,
    image-generalize) then install PAI's software, EC2 creates a private AMI with your AWS credentials, and EDH
    deletes the builder. Needs your own EDH token (`pai edh login`; you must be a member of the image-bake
    project) and the PAI image policy on your AWS identity.

    \b
    Example:
      pai edh image bake                       # the plan, with the exact EDH and SSM requests
      pai edh image bake --execute --yes       # bake; then: pai edh admin stack create --from-image <ami-id>
    """
    inv = BakeInvocation(ctx, "image.bake", as_json)

    def run():
        plan = plan_bake(inv, recipe, project, stack, instance_type, disk, addons, timeout_text, boot_timeout_text)
        lines = plan_lines(plan, execute)
        if not execute:
            return {**plan_data(plan), "dry_run": True}, lines
        if not inv.json:
            for line in lines:
                click.echo(redact(line), err=True)
        price = f", about ${plan['price_usd']:,.2f}/h" if plan["price_usd"] else ""
        inv.confirm(f"Create the builder {plan['builder_name']} ({plan['instance_type']}{price}) and bake "
                    f"{plan['image_name']}? GPU time is billed until the builder is deleted.", yes)
        data = execute_bake(inv, plan, keep_builder_on_failure)
        facts, ami = data["facts"], data["ami_id"]
        next_steps = [f"pai edh admin stack create --from-image {ami} --dry-run",
                      f"pai edh admin stack create --from-image {ami}"]
        out = [
            f"AMI {ami} ({plan['image_name']}) is available and private: Isaac Sim {facts.get('isaac_sim', '?')}, "
            f"Isaac Lab {facts.get('isaac_lab', '?')}, NVIDIA {facts.get('driver', '?')} from EDH's bootstrap, "
            f"kernel {facts.get('kernel', '?')}",
            f"Bake took {data['duration_seconds'] // 60} min; the builder {plan['builder_name']} was "
            f"{'deleted' if data['builder']['deleted'] else 'NOT deleted (see the warning)'}.",
            "Next (an EDH admin, with their own admin token):",
            *(f"  {step}" for step in next_steps),
            "Then test it on a desktop of the new stack before users rely on it: "
            "pai edh desktop install <desktop> --smoke --accept-eula",
        ]
        return {**plan_data(plan), **data, "dry_run": False, "next_steps": next_steps}, out

    inv.execute(run)


def _describe_pai_images(ec2, family=None) -> list:
    filters = [{"Name": "tag-key", "Values": ["pai:stack"]}]
    if family:
        filters.append({"Name": "tag:pai:stack", "Values": [family]})
    images, token = [], None
    while True:
        kwargs = {"Owners": ["self"], "Filters": filters}
        if token:
            kwargs["NextToken"] = token
        page = ec2.describe_images(**kwargs)
        images += page.get("Images", [])
        token = page.get("NextToken")
        if not token:
            return sorted(images, key=lambda i: i.get("CreationDate") or "", reverse=True)


def image_view(image: dict, catalogs: dict) -> dict:
    tags = tag_dict(image.get("Tags"))
    return {
        "ami_id": image.get("ImageId"),
        "name": image.get("Name"),
        "state": image.get("State"),
        "created": image.get("CreationDate"),
        "public": bool(image.get("Public")),
        "stack": tags.get("pai:stack"),
        "recipe_version": tags.get("pai:recipe-version"),
        "isaac_sim": tags.get("pai:isaac-sim"),
        "isaac_lab": tags.get("pai:isaac-lab"),
        "driver": tags.get("pai:driver"),
        "kernel": tags.get("pai:kernel"),
        "builder": tags.get("pai:builder"),
        "desktop_release": tags.get("pai:desktop-release"),
        "validated": tags.get("pai:validated") == "true",
        "protected": tags.get("pai:protected") == "true",
        "catalog": catalog_slots(catalogs, image.get("ImageId")),
    }


def _bake_project(settings) -> str:
    return getattr(settings, "image_bake_project", None) or DEFAULT_BAKE_PROJECT


def _builders(ec2, project: str, cluster_id: str | None) -> list:
    """Builder desktops in EC2: EDH desktops of the bake project whose desktop name starts with paibake."""
    filters = [{"Name": "tag:edh:JobProject", "Values": [project]},
               {"Name": "tag:edh:NodeType", "Values": ["dcv_node"]},
               {"Name": "tag:edh:JobName", "Values": [f"{BUILDER_NAME_PREFIX}*"]},
               {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]
    if cluster_id:
        filters.append({"Name": "tag:edh:ClusterId", "Values": [cluster_id]})
    rows, token = [], None
    while True:
        kwargs = {"Filters": filters}
        if token:
            kwargs["NextToken"] = token
        page = ec2.describe_instances(**kwargs)
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                tags = tag_dict(instance.get("Tags"))
                rows.append({"instance_id": instance.get("InstanceId"), "state": (instance.get("State") or {}).get("Name"),
                             "instance_type": instance.get("InstanceType"), "launched": str(instance.get("LaunchTime")),
                             "desktop": tags.get("edh:JobName"), "owner": tags.get("edh:JobOwner")})
        token = page.get("NextToken")
        if not token:
            return rows


@image.command("list")
@click.option("--stack", "family", default=None, help="Only images of this family (tag pai:stack).")
@click.option("--builders", is_flag=True, help="List builder desktops left by interrupted bakes instead.")
@json_option
@click.pass_context
def list_cmd(ctx, family, builders, as_json):
    """PAI images in this account and Region, with their version-catalog slot."""
    inv = Invocation(ctx, "image.list", as_json)

    def run():
        session = inv.aws()
        ec2 = session.client("ec2")
        if builders:
            project = _bake_project(inv.settings)
            rows = _builders(ec2, project, getattr(inv.settings, "cluster_id", None))
            if not rows:
                return {"builders": [], "project": project}, [f"No builder desktops (project {project}) found."]
            lines = table(["INSTANCE", "STATE", "TYPE", "LAUNCHED", "DESKTOP", "OWNER"],
                          [[r["instance_id"], r["state"], r["instance_type"], r["launched"], r["desktop"], r["owner"]]
                           for r in rows])
            lines.append("Its owner removes a leftover builder with `pai edh desktop delete <desktop> --yes`.")
            return {"builders": rows, "project": project}, lines
        catalogs = catalogs_or_empty(inv, session.client("ssm"))
        views = [image_view(i, catalogs) for i in _describe_pai_images(ec2, family)]
        for view in views:
            if view["public"]:
                inv.warn(f"{view['ami_id']} is public; PAI images must be private "
                         f"(aws ec2 modify-image-attribute --image-id {view['ami_id']} --launch-permission "
                         "'Remove=[{Group=all}]')")
        rows = [[v["ami_id"], v["name"], (v["created"] or "")[:16], v["state"], v["recipe_version"], v["isaac_sim"],
                 v["isaac_lab"], v["driver"], "yes" if v["validated"] else "no", ", ".join(v["catalog"]) or "-"]
                for v in views]
        lines = table(["AMI", "NAME", "CREATED", "STATE", "RECIPE", "ISAAC SIM", "ISAAC LAB", "DRIVER", "VALIDATED",
                       "CATALOG"], rows) if rows else ["No PAI images found (tag pai:stack) in this Region."]
        return {"images": views, "catalogs": catalogs}, lines

    inv.execute(run)


def _manifest_from_logs(logs, command_id, log_group=LEGACY_BAKE_LOG_GROUP) -> dict | None:
    token, found = None, None
    while True:
        kwargs = {"logGroupName": log_group, "logStreamNamePrefix": f"{command_id}/",
                  "filterPattern": '?"PAI-IMAGE-MANIFEST" ?"PAI-MANIFEST"'}
        if token:
            kwargs["nextToken"] = token
        page = logs.filter_log_events(**kwargs)
        for event in page.get("events", []):
            for line in str(event.get("message", "")).splitlines():
                match = LEGACY_MANIFEST_RE.search(line)
                if match:
                    try:
                        value = json.loads(match.group(1))
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        found = value
        token = page.get("nextToken")
        if not token:
            return found


def _log_groups(ssm) -> list:
    """Where bake output may be: the log group of PAI's desktop documents here, then the earlier bake log group."""
    groups = []
    try:
        doc = json.loads(ssm.get_parameter(Name=DESKTOP_SOFTWARE_PARAMETER)["Parameter"]["Value"])
        group = doc.get("log_group") if isinstance(doc, dict) else None
        if isinstance(group, str) and LOG_GROUP_RE.match(group):
            groups.append(group)
    except Exception:  # noqa: BLE001 - not deployed, no permission: only the earlier group remains
        pass
    return groups + [LEGACY_BAKE_LOG_GROUP]


@image.command("show")
@click.argument("ami_id")
@click.option("--manifest", "with_manifest", is_flag=True, help="Also fetch the manifest from the bake output.")
@json_option
@click.pass_context
def show_cmd(ctx, ami_id, with_manifest, as_json):
    """One image: versions, tags, snapshots and catalog slot."""
    inv = Invocation(ctx, "image.show", as_json)

    def run():
        if not AMI_RE.match(ami_id):
            raise Exit(EXIT_USAGE, f"invalid AMI id {ami_id!r}")
        session = inv.aws()
        ec2 = session.client("ec2")
        try:
            images = ec2.describe_images(ImageIds=[ami_id]).get("Images", [])
        except Exception as exc:  # noqa: BLE001
            if client_error_code(exc) in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"):
                images = []
            else:
                raise
        if not images:
            raise Exit(EXIT_NOT_FOUND, f"AMI {ami_id} not found in this account and Region")
        image_doc = images[0]
        tags = tag_dict(image_doc.get("Tags"))
        if "pai:stack" not in tags:
            inv.warn(f"{ami_id} has no pai:stack tag: it is not a PAI desktop image")
        if image_doc.get("Public"):
            inv.warn(f"{ami_id} is public; PAI images must be private")
        ssm = session.client("ssm")
        view = image_view(image_doc, catalogs_or_empty(inv, ssm))
        view["architecture"] = image_doc.get("Architecture")
        view["root_device"] = image_doc.get("RootDeviceName")
        view["snapshots"] = [
            {"device": m.get("DeviceName"), "snapshot_id": m["Ebs"].get("SnapshotId"),
             "size_gb": m["Ebs"].get("VolumeSize"), "encrypted": m["Ebs"].get("Encrypted")}
            for m in image_doc.get("BlockDeviceMappings", []) if m.get("Ebs")]
        view["tags"] = {k: v for k, v in sorted(tags.items()) if k.startswith("pai:") or k in ("Name", "Project")}
        if with_manifest:
            command_id = tags.get("pai:bake-command-id")
            view["manifest"] = None
            if command_id:
                logs = session.client("logs")
                for group in _log_groups(ssm):
                    try:
                        view["manifest"] = _manifest_from_logs(logs, command_id, group)
                    except Exception as exc:  # noqa: BLE001
                        if client_error_code(exc) not in ("ResourceNotFoundException", *DENIED_CODES):
                            raise
                    if view["manifest"]:
                        break
            if view["manifest"] is None:
                inv.warn("no manifest found in the bake output (PAI's documents also keep it on every desktop made "
                         "from this image: pai edh desktop install <desktop> --status)")
        lines = [f"{view['ami_id']}  {view['name']}  ({view['state']}, created {view['created']})"]
        for key in ("stack", "recipe_version", "isaac_sim", "isaac_lab", "driver", "kernel", "builder"):
            lines.append(f"  {key.replace('_', ' '):<15} {view[key] or '-'}")
        lines.append(f"  {'validated':<15} {'yes' if view['validated'] else 'no'}")
        lines.append(f"  {'protected':<15} {'yes' if view['protected'] else 'no'}")
        lines.append(f"  {'catalog':<15} {', '.join(view['catalog']) or '-'}")
        for snap in view["snapshots"]:
            lines.append(f"  snapshot        {snap['snapshot_id']} {snap['size_gb']} GiB "
                         f"{'encrypted' if snap['encrypted'] else 'NOT encrypted'} ({snap['device']})")
        if with_manifest and view.get("manifest"):
            lines.append("  manifest:")
            lines += ["    " + line for line in json.dumps(view["manifest"], indent=2, sort_keys=True).splitlines()]
        return view, lines

    inv.execute(run)
