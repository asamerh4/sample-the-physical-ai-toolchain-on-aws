"""`pai edh desktop install`: the PAI software on your own EDH GPU desktop, through SSM Run Command.

    pai edh desktop install NAME                         install or update (watches when on a terminal)
    pai edh desktop install NAME --addons ros2,docker    then add-ons, one at a time
    pai edh desktop install NAME --status [--follow]     what is installed, what runs now
    pai edh desktop install NAME --logs [--step base]    step logs of the last run
    pai edh desktop install NAME --cancel                stop the running PAI job
    pai edh desktop install NAME --remove-addon ros2     remove an add-on
    pai edh desktop create NAME --install                create, wait for EDH's own setup, install

How it works
    Whoever did the one-time setup applied edh-on-aws/infra with enable_desktop_software=true. That created
    PAI-owned SSM Command documents (one setup document whose steps SSM Agent runs in order: prepare, preflight,
    base, owner, Isaac Sim, Isaac Lab, containers, pai, owner-trees, verify, finish; one document per add-on; small status,
    cancel and logs documents), a CloudWatch log group, and the settings parameter
    ``/<project_name>/edh/desktop-software`` (``edh.desktopSoftwareParameter`` or
    ``PAI_EDH_DESKTOP_SOFTWARE_PARAMETER`` name another one). This command reads that parameter, reads the
    setup document (its parameters and the stage revisions it carries) and sends the documents with Run
    Command. They run as root on the desktop, never install or replace a GPU driver (EDH manages it), never
    change the kernel and never reboot. A re-run skips every finished stage whose revision is unchanged, so
    the same command after a PAI release updates only what changed.

Identities (both your own)
    - Your EDH token reads your own desktop list. The desktop and its instance id come only from that list: a
      NAME or --uuid that is not yours stops with exit 4 before any AWS call. On a desktop, NAME may be left
      out: the command reads the instance's EDH tags from the instance metadata and still resolves the desktop
      through your list.
    - Your own AWS identity (SigV4: the default credential chain, or edh.awsProfile) sends the commands. EC2
      instance-role credentials are refused (exit 3): on an EDH desktop that role is shared by every desktop
      and every local account, so it never runs commands for anyone. Sign in with your own identity instead,
      for example ``aws sso login --profile <profile>``, preferably on your laptop. With only the desktop's
      role, ``--status`` still works on the desktop, from the status snapshot the documents keep there.

What is sent
    Only documents that the settings parameter names, always at version $DEFAULT, to the one instance from
    your list, with the parameters the deployed document declares, checked against the document's own
    patterns. Output goes to the PAI log group; there is no S3 output, no notification and no service role. At
    most two PAI commands are in flight per desktop (status included; a cancel may be a third), and status is
    sent at most once a minute per desktop, so EDH's own short commands always find a free SSM Agent worker.
    ``--no-wait`` sends the setup only; add-ons are sent one at a time after the setup, while watching.

Output and exit codes
    Everything that comes back from the desktop (step output, log lines, status values) is stripped of
    terminal control sequences and redacted before it is printed. ``--json`` prints one pai.edh/v1 envelope;
    with ``--watch`` one JSON line per event. Exit codes: 0 done, 1 cancelled or detached, 2 usage or a refused
    target, 3 EDH token or AWS identity, 4 not yours or not deployed, 5 a stage failed, 6 EDH's own setup, a
    step timeout or the watch limit, 7 throttling or network, 8 the desktop's state, its agent or busy, 9 the
    verify step failed. Ctrl-C while watching detaches and never cancels: the run continues on the desktop.

Settings parameter (JSON, written by edh-on-aws/infra; this CLI reads schema major 1)::

    {"schema": "pai.edh.desktop-software/1", "cluster_id": "<cluster_id>", "release": 3, "min_release": 3,
     "setup_revision": "<16 hex>", "log_group": "/aws/ssm/<prefix>-edh-<cluster_id>-desktop",
     "documents": {"setup": {"name": "<prefix>-edh-<cluster_id>-desktop-setup", "version": "4",
                             "revision": "<16 hex>", "kind": "setup"}, "status": {...}, "cancel": {...},
                   "logs": {...}, "addon-ros2": {...}},
     "addons": ["ros2", "docker", "isaaclab-image"],
     "run_command_reads": true, "cancel_command": false}

``run_command_reads = false`` (the account's Run Command history is not readable for PAI users) makes the command
follow runs through the PAI log group only; ``cancel_command = true`` (the optional ssm:CancelCommand grant) lets
``--cancel`` drop a command that the desktop has not picked up yet. Both may also sit in an ``options`` object.
Optional: ``stages`` (the setup's revision stages), ``estimates.stages.<stage>.download_gb`` (shown in the plan),
and ``delivery_timeout`` (seconds) in a document entry to override the window the command is delivered in.

What the documents print and this command reads: the status document's one line (``schema``
``pai.desktop.status/1``: ``edh.state`` (or ``edh.bootstrap``) ``done`` or ``waiting``, ``stages``, ``addons``,
``job`` with ``stale``, ``queue``, ``last``), the finish step's summary line (``"pai": "desktop-finish"`` or
``schema`` ``pai.desktop.summary/1``), ``FATAL: <reason>`` lines, ``PAI-PROGRESS <stage> <done>/<total> <unit>
<text>`` lines, and the identity lines of each rendered step (``PAI_STEP_KIND``, ``PAI_STAGE``, ``PAI_STAGE_REV``,
``PAI_EXPECT``, ``PAI_RELEASE``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

from pai.edh import cmd_desktop as _desktop
from pai.edh.credentials import format_time, redact
from pai.edh.output import (
    EXIT_ABORTED, EXIT_AUTH, EXIT_CHECKS_FAILED, EXIT_CONFLICT, EXIT_EDH_ERROR, EXIT_NAMES, EXIT_NOT_FOUND,
    EXIT_TIMEOUT, EXIT_TRANSPORT, EXIT_USAGE, emit,
)

Exit = _desktop.Exit

_DS = "/api/dcv/virtual_desktops"
# Endpoints these commands call with the user's EDH token (merged into the doctor's scope check).
REQUIRED_SCOPES = {
    "desktop install (also --status, --cancel, --logs, --remove-addon)": [("GET", f"{_DS}/list"),
                                                                           ("GET", f"{_DS}/session_state")],
    "desktop install --start": [("GET", f"{_DS}/list"), ("GET", f"{_DS}/session_state"), ("PUT", f"{_DS}/start")],
}

SETTINGS_SCHEMA_PREFIX = "pai.edh.desktop-software/"
SETTINGS_SCHEMA_MAJOR = "1"
STATUS_SCHEMA_PREFIX = "pai.desktop.status/"
SUMMARY_SCHEMA_PREFIX = "pai.desktop.summary/"
DEFAULT_SETTINGS_PARAMETER = "/physical-ai/edh/desktop-software"
ENV_SETTINGS_PARAMETER = "PAI_EDH_DESKTOP_SOFTWARE_PARAMETER"
DOCUMENT_VERSION = "$DEFAULT"  # never another version: older versions stay callable, but they are retired
STAGES = ("base", "isaacsim", "isaaclab", "containers", "pai")
GPU_STAGES = ("isaacsim", "isaaclab", "containers")
OP_KEYS = ("status", "cancel", "logs")
# Parameters this CLI knows per document kind; others keep their defaults, and the CLI warns about the skew.
KNOWN_PARAMETERS = {"setup": {"RunId", "Stages", "Mode", "Smoke", "AcceptEula"},
                    "addon": {"RunId", "Mode", "Tools"},
                    "status": set(), "cancel": {"RunId"}, "logs": {"Step", "RunId", "Lines"}}
DEFAULT_INSTALL_DISK_GB = 200

SETTINGS_PARAMETER_RE = re.compile(r"^/[A-Za-z0-9_.-]{1,64}(?:/[A-Za-z0-9_.-]{1,64}){1,8}$")
DOC_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,128}$")
DOC_KEY_RE = re.compile(r"^(?:setup|status|cancel|logs|addon-[a-z0-9][a-z0-9-]{1,30})$")
RUNTIME_KEY = "runtime"   # the runtime library document: read by the documents on the desktop, never sent
LOG_GROUP_RE = re.compile(r"^[A-Za-z0-9_./#-]{1,512}$")
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")
REV_RE = re.compile(r"^[0-9a-f]{16}$")
STAGE_RE = re.compile(r"^[a-z]{3,12}$")
ADDON_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
TOOL_RE = re.compile(r"^[a-z0-9-]{2,24}$")
STEP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
VERSION_RE = re.compile(r"^[1-9][0-9]{0,5}$")
COMMAND_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
INSTANCE_SESSION_RE = re.compile(r":assumed-role/[^/]+/i-[0-9a-f]{8,17}$")
MACHINE_CREDENTIAL_METHODS = ("iam-role", "ec2-credentials-file")
REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d$")

DELIVERY_TIMEOUT = 1800      # setup and add-ons: SSM drops a command the agent has not picked up by then
OP_DELIVERY_TIMEOUT = 60     # status, cancel and logs
MAX_DELIVERY_TIMEOUT = 2592000
WATCH_LIMIT = "3h"
POLL_FAST, POLL_SLOW, FAST_PHASE = 10, 20, 120
OP_POLL = 3
OP_RESULT_WAIT = 120         # an op document answers within 60 s once delivered
APPEAR_WAIT = 90             # SSM is eventually consistent right after SendCommand
STATUS_MIN_INTERVAL = 60     # at most one status command a minute per desktop
BOOTSTRAP_WAIT = 45 * 60
BOOTSTRAP_POLL = 60
MAX_IN_FLIGHT = 2            # PAI commands per desktop, status included (a cancel may be a third)
AGENT_WAIT = 300
AGENT_POLL = 30
INSTANCE_ID_WAIT = 180
CANCEL_SETTLE = 180
SEND_ATTEMPTS = 4            # SendCommand, never retried by botocore: see Desk.send
SEND_LOOKUPS = 3             # reads of the Run Command history before a resend (it is eventually consistent)
THROTTLE_LIMIT = 6
PROGRESS_EVERY = 15
TAIL_LINES = 40
LINE_LIMIT = 8192
FIRST_INSTALL_MIN_FREE_GB = 80
LOCAL_STATUS = Path("/var/lib/pai-desktop-public/status.json")
LOCAL_STATUS_LIMIT = 64 * 1024
IMDS = "http://169.254.169.254/latest"
SSO_CACHE = Path("~/.aws/sso/cache")

# Exit codes of the PAI steps -> (CLI exit code, kind).
STEP_EXIT = {
    1: (EXIT_EDH_ERROR, "install-failed"),
    64: (EXIT_USAGE, "invalid-parameter"),
    65: (EXIT_USAGE, "wrong-target"),
    69: (EXIT_EDH_ERROR, "missing-prerequisite"),
    70: (EXIT_CONFLICT, "reboot-needed"),
    73: (EXIT_CONFLICT, "desktop-busy"),
    75: (EXIT_TIMEOUT, "edh-setup-pending"),
    143: (EXIT_ABORTED, "cancelled"),
}
FINAL = frozenset({"Success", "Failed", "Cancelled", "TimedOut"})
RERUN = "Re-run the same command: finished stages are skipped."
NOT_DEPLOYED = ("PAI desktop software is not deployed in this account and Region. Ask whoever did the one-time "
                "setup to apply edh-on-aws/infra with enable_desktop_software=true.")
SHARED_ROLE = ("these AWS credentials belong to an EC2 instance role; on an EDH desktop that role is shared by every "
               "desktop and every local account, so PAI never runs desktop commands with it")
CAVEAT_LOGS = ("the result is read from the PAI log group, which every desktop of the cluster can write to; the "
               "Run Command status (when your identity may read it) is authoritative")

# Indirections that the tests replace.
_sleep = time.sleep
_now = time.monotonic


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _interactive() -> bool:
    return sys.stdin.isatty()


def _terminal() -> bool:
    return sys.stdout.isatty()


# ---------------------------------------------------------------------------------------------------------
# Remote strings: never trusted on a terminal
# ---------------------------------------------------------------------------------------------------------

_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"                         # CSI: colours, cursor movement, erase
    r"|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)?"           # OSC: titles, hyperlinks, clipboard writes
    r"|\x1b[PX^_][^\x1b\n]*(?:\x1b\\)?"                # DCS, SOS, PM, APC (an unterminated one ends at the line)
    r"|\x1b[ -/]*[0-~]"                                # any other escape sequence
    r"|\x9b[0-?]*[ -/]*[@-~]"                          # 8-bit CSI
    r"|[\x90\x98\x9d\x9e\x9f][^\x07\x9c\n]*(?:\x07|\x9c)?"  # 8-bit DCS, SOS, OSC, PM, APC
)
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def sanitize(value, limit: int = LINE_LIMIT) -> str:
    """A string from the desktop or from AWS, made safe to print: ANSI, OSC and other escape sequences, C0 and C1
    control characters (except newline and tab) and bidirectional overrides removed, each line capped, then
    redacted."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = _ESCAPES.sub("", text.replace("\r\n", "\n"))
    text = _CONTROLS.sub("", text)
    lines = [line if len(line) <= limit else line[:limit] + " [cut]" for line in text.split("\n")]
    return redact("\n".join(lines))


def sanitize_obj(obj, depth: int = 0):
    """A sanitized copy of JSON-like data from the desktop (bounded in depth and size)."""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        return {sanitize(k, 64): sanitize_obj(v, depth + 1) for k, v in list(obj.items())[:200]}
    if isinstance(obj, list):
        return [sanitize_obj(v, depth + 1) for v in obj[:200]]
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, float)):
        return obj
    return sanitize(obj, 2000)


def _last_lines(text, count: int = TAIL_LINES) -> list:
    lines = [line.rstrip() for line in sanitize(text).split("\n")]
    lines = [line for line in lines if line.strip()]
    return lines[-count:]


def _json_lines(text):
    """JSON objects on their own lines, last first."""
    for line in reversed(str(text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                yield value


def fatal_reason(text) -> str | None:
    """The reason a PAI step printed with its ``FATAL:`` line (the last one), sanitized."""
    found = None
    for line in str(text or "").splitlines():
        match = re.search(r"\bFATAL:\s*(.+)$", line)
        if match:
            found = match.group(1)
    return sanitize(found, 500).strip() or None if found else None


def op_refusal(text) -> tuple:
    """(reason, rc) of a refusing op document: status, cancel and logs print one JSON line with the reason
    (``error``, ``detail``) and their exit code (``rc``) instead of a FATAL line; (FATAL reason, None) otherwise."""
    for value in _json_lines(text):
        reason, rc = value.get("error") or value.get("detail"), value.get("rc")
        if isinstance(reason, str) and reason.strip() and isinstance(rc, int) and not isinstance(rc, bool):
            return sanitize(reason, 500).strip(), rc
    return fatal_reason(text), None


# Why an op document (status, cancel, logs) refused, by its exit code: (CLI exit code, kind, hint).
OP_REFUSALS = {
    64: (EXIT_CONFLICT, "agent-too-old",
         "The desktop's SSM Agent must be 3.3.2746.0 or later (it passes parameters as environment variables), or "
         "the deployed documents must be rendered again; ask whoever did the one-time setup."),
    65: (EXIT_USAGE, "wrong-target",
         "A retired document version means that the PAI administrator's update may still be in progress: try "
         "again in a few minutes. Otherwise this is not an Ubuntu 24.04 x86_64 desktop of this cluster."),
    75: (EXIT_CONFLICT, "settings-unreadable",
         "The desktop reads the PAI settings parameter (its release floor) with EDH's desktop role: check the "
         "desktop's egress to the SSM endpoint, and that the desktop read policy is attached to EDH's desktop role "
         "(one-time setup step OP-I3)."),
}


def op_refused(key, target, rc, reason) -> InstallExit:
    code, kind, hint = OP_REFUSALS.get(rc, (EXIT_EDH_ERROR, f"{key}-failed", None))
    return InstallExit(code, f"the {key} document refused {target.name}: {reason or f'exit {rc}'}", hint=hint,
                       kind=kind, data={"desktop": target.ref(), "document": key, "rc": rc, "reason": reason})


def op_exit(key, target, outcome, text) -> InstallExit | None:
    """The exit for an op command that ran on the desktop and failed, with the desktop's own reason; None when the
    step never ran or was cut off (no answer: the desktop may be restarting)."""
    rc = next((s["rc"] for s in outcome.steps if s["status"] == "Failed" and isinstance(s["rc"], int)), None)
    if outcome.status != "Failed" or rc is None or rc < 0:
        return None
    reason, said = op_refusal(text)
    return op_refused(key, target, said if said is not None else rc, reason)


# ---------------------------------------------------------------------------------------------------------
# Errors, the invocation and output
# ---------------------------------------------------------------------------------------------------------

class InstallExit(Exit):
    """An expected end of an install command, with a ``kind`` for the JSON error object."""

    def __init__(self, code, message, hint=None, data=None, stage=None, kind=None):
        super().__init__(code, message, hint=hint, data=data, stage=stage)
        self.kind = kind


class AwsError(Exception):
    """A failed AWS call, reduced to its error code and a sanitized message."""

    def __init__(self, code: str, message: str, operation: str):
        super().__init__(f"{operation}: {code}: {message}")
        self.code, self.message, self.operation = code, sanitize(message, 600), operation

    @property
    def denied(self) -> bool:
        return self.code in _DENIED

    @property
    def throttled(self) -> bool:
        return self.code in _THROTTLED


_DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedAccess",
           "AuthorizationError"}
_THROTTLED = {"ThrottlingException", "Throttling", "TooManyRequestsException", "RequestLimitExceeded",
              "ThrottledException", "RateExceeded", "RequestThrottled", "SlowDown"}
_EXPIRED = {"ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId", "UnrecognizedClientException",
            "InvalidSignatureException", "SignatureDoesNotMatch", "IncompleteSignature",
            "MissingAuthenticationToken", "AuthFailure", "NoCredentials", "CredentialsExpired"}
# Errors after which a request may still have been carried out (no answer, or a server error).
_MAYBE_DONE = {"Transport", "InternalServerError", "InternalServerException", "InternalFailure", "ServiceUnavailable",
               "ServiceUnavailableException"}


def login_hint(settings) -> str:
    profile = getattr(settings, "aws_profile", None)
    if profile:
        return f"Sign in with your own AWS identity: aws sso login --profile {profile}"
    return ("Sign in with your own AWS identity, for example `aws sso login --profile <profile>` "
            "(and set edh.awsProfile to that profile).")


def aws_exit(err: AwsError, action: str, settings=None) -> InstallExit:
    """The documented exit code and hint for a failed AWS call."""
    if err.code in _EXPIRED:
        return InstallExit(EXIT_AUTH, f"your AWS credentials are missing or expired ({action})",
                           hint=login_hint(settings), kind="aws-credentials")
    if err.denied:
        return InstallExit(EXIT_AUTH, f"your AWS identity may not {action} ({err.code})",
                           hint="The PAI desktop user policy is not attached to your AWS identity (one-time setup "
                                "step OP-A1), the desktop belongs to someone else (owner scope), or it belongs to "
                                "another EDH cluster.", kind="access-denied")
    if err.throttled:
        return InstallExit(EXIT_TRANSPORT, f"AWS throttled the requests ({action}); retry later",
                           kind="throttled")
    if err.code == "Transport":
        return InstallExit(EXIT_TRANSPORT, f"cannot reach AWS ({action}): {err.message}",
                           hint="Check your network path to the AWS endpoints (proxy, VPN, DNS).", kind="transport")
    if err.code == "NoRegion":
        return InstallExit(EXIT_USAGE, "no AWS Region is set",
                           hint="Set edh.region to EDH's Region (`pai edh init` writes it) or AWS_DEFAULT_REGION.")
    if err.code == "InvalidInstanceId":
        return InstallExit(EXIT_CONFLICT, f"SSM cannot reach the desktop's instance ({action})",
                           hint="Wait a minute, or start the desktop. If it persists, check the desktop's egress to "
                                "the SSM endpoints (NAT or VPC endpoints).", kind="agent-offline")
    if err.code in ("InvalidDocument", "InvalidDocumentVersion"):
        return InstallExit(EXIT_NOT_FOUND, f"a PAI desktop document is missing ({action}): {err.message}",
                           hint=NOT_DEPLOYED, kind="not-deployed")
    if err.code in ("InvalidParameters", "ValidationException", "ParamValidation"):
        return InstallExit(EXIT_USAGE, f"AWS refused the request ({action}): {err.message}", kind="invalid")
    return InstallExit(EXIT_EDH_ERROR, f"AWS call failed ({action}): {err.code}: {err.message}", kind="aws-error")


class InstallRun(_desktop.Run):
    """The `desktop install` invocation: cmd_desktop's Run plus the AWS session, JSON lines and error kinds.

    Tests inject ``settings``, ``client`` (EDH), ``aws_session`` and ``imds`` through ``ctx.obj``.
    """

    def __init__(self, ctx, command, as_json=False):
        super().__init__(ctx, command, as_json)
        self.stream = False  # JSON lines (--watch --json)

    def event(self, kind, **data):
        if self.json and self.stream:
            emit({"event": kind, **data}, "jsonl", command=self.command)

    def _finish_ok(self, data, lines):
        if self.json:
            emit(data, "jsonl" if self.stream else "json", command=self.command, warnings=self.warnings)
            return
        for line in lines or ():
            click.echo(redact(line))

    def _finish_error(self, exc):
        message = redact(exc.message)
        if self.json:
            error = {"code": EXIT_NAMES.get(exc.code, EXIT_NAMES[EXIT_EDH_ERROR]), "exit": exc.code,
                     "message": message}
            for key in ("hint", "stage", "kind"):
                value = getattr(exc, key, None)
                if value:
                    error[key] = redact(value)
            emit(exc.data, "jsonl" if self.stream else "json", command=self.command, warnings=self.warnings,
                 error=error, ok=False)
        else:
            click.secho(f"error: {message}", fg="red", err=True)
            if exc.hint:
                click.echo(redact(exc.hint), err=True)
            if getattr(exc, "request_id", None):
                click.echo(f"EDH request id: {exc.request_id}", err=True)
        self.ctx.exit(exc.code)


def _event(run, kind, **data):
    if getattr(run, "stream", False):
        run.event(kind, **data)


def _show(run, line):
    """A line of a follow view: text on stdout, or a JSON line event with --json (never text into JSON)."""
    if run.json:
        _event(run, "line", text=line)
    else:
        click.echo(redact(line))


# ---------------------------------------------------------------------------------------------------------
# AWS: the caller's own identity, never an instance role
# ---------------------------------------------------------------------------------------------------------

class Aws:
    """boto3 clients with the caller's own AWS credentials; every call goes through ``call``."""

    def __init__(self, run, region=None):
        self.run = run
        self.session = None
        self.region = None
        self.identity = {}
        self.method = ""
        self._region_hint = region
        self._clients = {}

    def open(self):
        settings = self.run.settings
        session = self.run.obj.get("aws_session")
        try:
            if session is None:
                import boto3  # lazy: keeps `pai --help` fast

                session = boto3.session.Session(profile_name=getattr(settings, "aws_profile", None) or None,
                                                region_name=getattr(settings, "region", None) or None)
                self.run.obj["aws_session"] = session
            credentials = session.get_credentials()
        except Exception as exc:  # noqa: BLE001 - a missing profile, an expired SSO token, a broken AWS config
            raise InstallExit(EXIT_AUTH, f"no usable AWS credentials ({type(exc).__name__}: {sanitize(exc, 300)})",
                              hint=login_hint(settings), kind="aws-credentials")
        if credentials is None:
            raise InstallExit(EXIT_AUTH, "no AWS credentials", hint=login_hint(settings), kind="aws-credentials")
        self.method = str(getattr(credentials, "method", "") or "")
        if self.method in MACHINE_CREDENTIAL_METHODS:
            raise InstallExit(EXIT_AUTH, SHARED_ROLE, hint=login_hint(settings), kind="shared-role")
        self.session = session
        self.region = getattr(session, "region_name", None) or self._region_hint
        if not self.region:
            raise aws_exit(AwsError("NoRegion", "", "configure"), "configure")
        identity = self.call("sts", "get_caller_identity", action="read your AWS identity")
        arn = str(identity.get("Arn") or "")
        if INSTANCE_SESSION_RE.search(arn):
            raise InstallExit(EXIT_AUTH, SHARED_ROLE, hint=login_hint(settings), kind="shared-role")
        self.identity = {"account": str(identity.get("Account") or ""), "arn": arn}
        return self

    def client(self, service, once=False):
        """A client with botocore's adaptive retries, or (``once``) one that sends every request exactly once: for
        SendCommand, which has no idempotency token, so a retry after a lost answer would start a second command."""
        key = f"{service}:once" if once else service
        if key not in self._clients:
            kwargs = {"region_name": self.region}
            try:
                from botocore.config import Config

                retries = {"mode": "standard", "max_attempts": 1} if once else {"mode": "adaptive", "max_attempts": 8}
                kwargs["config"] = Config(retries=retries, connect_timeout=10, read_timeout=40)
            except ImportError:  # pragma: no cover - botocore comes with boto3
                pass
            self._clients[key] = self.session.client(service, **kwargs)
        return self._clients[key]

    def call(self, service, operation, action=None, once=False, **params):
        """One AWS call; botocore errors become AwsError (or, with ``action``, the mapped InstallExit). Anything
        else (a programming error) is not hidden behind an exit code."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return getattr(self.client(service, once), operation)(**params)
        except (BotoCoreError, ClientError) as exc:
            err = _aws_error(exc, operation)
            if action:
                raise aws_exit(err, action, self.run.settings)
            raise err


def _aws_error(exc, operation) -> AwsError:
    response = getattr(exc, "response", None)
    if isinstance(response, dict) and "Error" in response:
        error = response.get("Error") or {}
        return AwsError(str(error.get("Code") or "Unknown"), str(error.get("Message") or ""), operation)
    name = type(exc).__name__
    if name in ("NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError", "SSOTokenLoadError",
                "UnauthorizedSSOTokenError", "TokenRetrievalError", "SSOError", "InvalidConfigError",
                "ProfileNotFound"):
        return AwsError("NoCredentials", f"{name}: {exc}", operation)
    if name in ("EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "SSLError",
                "ConnectionClosedError", "ProxyConnectionError", "HTTPClientError"):
        return AwsError("Transport", f"{name}: {exc}", operation)
    if name == "NoRegionError":
        return AwsError("NoRegion", str(exc), operation)
    if name == "ParamValidationError":
        return AwsError("ParamValidation", str(exc), operation)
    return AwsError(name, str(exc), operation)


# ---------------------------------------------------------------------------------------------------------
# The settings parameter and the documents
# ---------------------------------------------------------------------------------------------------------

def settings_parameter(settings) -> str:
    name = (os.environ.get(ENV_SETTINGS_PARAMETER) or getattr(settings, "desktop_software_parameter", None)
            or DEFAULT_SETTINGS_PARAMETER)
    name = str(name).strip()
    if not SETTINGS_PARAMETER_RE.fullmatch(name):
        raise InstallExit(EXIT_USAGE, f"invalid settings parameter name {name!r}",
                          hint="It is /<project_name>/edh/desktop-software (edh.desktopSoftwareParameter).")
    return name


@dataclass
class SoftwareSettings:
    """What the settings parameter says (validated)."""

    parameter: str
    cluster_id: str
    log_group: str
    documents: dict                      # key -> {"name", "version", "delivery_timeout"}
    release: int | None = None
    min_release: int | None = None
    setup_revision: str | None = None
    addons: tuple = ()
    tools: tuple = ()
    stages: tuple = ()
    run_command_reads: bool = True
    cancel_command: bool = False
    estimates: dict = field(default_factory=dict)  # stage -> download size in GB

    def name(self, key) -> str:
        entry = self.documents.get(key)
        if not entry:
            raise InstallExit(EXIT_NOT_FOUND, f"the PAI desktop document {key!r} is not deployed",
                              hint=NOT_DEPLOYED, kind="not-deployed")
        return entry["name"]

    def key_of(self, document_name) -> str | None:
        for key, entry in self.documents.items():
            if entry["name"] == document_name:
                return key
        return None

    def delivery(self, key) -> int:
        entry = self.documents.get(key) or {}
        default = OP_DELIVERY_TIMEOUT if key in OP_KEYS else DELIVERY_TIMEOUT
        return int(entry.get("delivery_timeout") or default)

    def view(self) -> dict:
        return {"parameter": self.parameter, "cluster_id": self.cluster_id, "release": self.release,
                "min_release": self.min_release, "setup_revision": self.setup_revision, "log_group": self.log_group,
                "documents": {k: {"name": v["name"], "version": v.get("version")} for k, v in self.documents.items()},
                "addons": list(self.addons), "tools": list(self.tools),
                "run_command_reads": self.run_command_reads, "cancel_command": self.cancel_command}


def _keys(value, pattern) -> tuple:
    if isinstance(value, dict):
        value = list(value)
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(str(v) for v in value if isinstance(v, str) and pattern.fullmatch(v)))


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def parse_settings(text, parameter, cluster_id) -> SoftwareSettings:
    """Validate the settings parameter. Document names must follow the documented pattern
    ``<prefix>-edh-<cluster_id>-desktop-<key>``, so a changed parameter can never name another document."""
    def bad(why):
        return InstallExit(EXIT_EDH_ERROR, f"the settings parameter {parameter} is not valid: {why}",
                           hint="Ask the PAI administrator to apply edh-on-aws/infra again.", kind="bad-settings")

    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise bad("it is not JSON")
    if not isinstance(data, dict):
        raise bad("it is not a JSON object")
    schema = str(data.get("schema") or "")
    if not schema.startswith(SETTINGS_SCHEMA_PREFIX):
        raise bad(f"unknown schema {sanitize(schema, 80)!r}")
    if schema[len(SETTINGS_SCHEMA_PREFIX):] != SETTINGS_SCHEMA_MAJOR:
        raise InstallExit(EXIT_EDH_ERROR, f"the PAI desktop documents use {sanitize(schema, 80)}, which this pai CLI "
                          "does not know", hint="Update the pai CLI to the PAI release the documents come from.",
                          kind="version-skew")
    deployed = str(data.get("cluster_id") or "")
    if not re.fullmatch(r"edh-[A-Za-z0-9]{1,32}", deployed):
        raise bad("no valid cluster_id")
    if cluster_id and deployed != cluster_id:
        raise InstallExit(EXIT_USAGE, f"the PAI desktop software in this account and Region is deployed for EDH "
                          f"cluster {deployed}, not {cluster_id}",
                          hint="Check edh.region and your AWS profile: they must point at EDH's own account and "
                               "Region.", kind="other-cluster")
    log_group = str(data.get("log_group") or "")
    if not LOG_GROUP_RE.fullmatch(log_group):
        raise bad("no valid log_group")
    documents = {}
    raw_documents = data.get("documents")
    if not isinstance(raw_documents, dict):
        raise bad("no documents")
    for key, entry in raw_documents.items():
        if not isinstance(key, str) or not DOC_KEY_RE.fullmatch(key):
            continue  # image documents and future kinds are never sent by this command
        name = entry.get("name") if isinstance(entry, dict) else entry
        name = str(name or "")
        if (not DOC_NAME_RE.fullmatch(name) or name.lower().startswith(("aws", "amazon", "amzn"))
                or not name.endswith(f"-edh-{deployed}-desktop-{key}")):
            raise bad(f"unexpected name for document {key!r}")
        version = str(entry.get("version") or "") if isinstance(entry, dict) else ""
        timeout = _int_or_none(entry.get("delivery_timeout")) if isinstance(entry, dict) else None
        documents[key] = {"name": name, "version": version if VERSION_RE.fullmatch(version) else None,
                          "delivery_timeout": timeout if timeout and 30 <= timeout <= MAX_DELIVERY_TIMEOUT else None}
    for required in ("setup", "status"):
        if required not in documents:
            raise bad(f"no {required} document")
    addons = tuple(a for a in _keys(data.get("addons"), ADDON_RE) if f"addon-{a}" in documents)
    if not addons:
        addons = tuple(k[len("addon-"):] for k in documents if k.startswith("addon-"))
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    reads = data.get("run_command_reads", options.get("run_command_reads", True))
    cancel = data.get("cancel_command", options.get("cancel_command", False))
    estimates = {}
    raw_estimates = data.get("estimates") if isinstance(data.get("estimates"), dict) else {}
    raw_stages = raw_estimates.get("stages") if isinstance(raw_estimates.get("stages"), dict) else {}
    for stage, entry in raw_stages.items():
        size = entry.get("download_gb") if isinstance(entry, dict) else None
        if isinstance(stage, str) and STAGE_RE.fullmatch(stage) and isinstance(size, (int, float)) \
                and not isinstance(size, bool) and 0 < size < 1000:
            estimates[stage] = float(size)
    setup_entry = raw_documents.get("setup") if isinstance(raw_documents.get("setup"), dict) else {}
    revision = str(data.get("setup_revision") or setup_entry.get("revision") or "")
    return SoftwareSettings(
        parameter=parameter, cluster_id=deployed, log_group=log_group, documents=documents,
        release=_int_or_none(data.get("release")), min_release=_int_or_none(data.get("min_release")),
        setup_revision=revision if REV_RE.fullmatch(revision) else None, addons=addons,
        tools=_keys(data.get("tools"), TOOL_RE), stages=_keys(data.get("stages"), STAGE_RE),
        run_command_reads=reads is not False, cancel_command=cancel is True,
        estimates=estimates)


def discover(aws, settings) -> SoftwareSettings:
    """Read the settings parameter with the caller's own identity."""
    name = settings_parameter(settings)
    try:
        reply = aws.call("ssm", "get_parameter", Name=name)
    except AwsError as err:
        if err.code == "ParameterNotFound":
            raise InstallExit(EXIT_NOT_FOUND, NOT_DEPLOYED, hint=f"The settings parameter {name} does not exist.",
                              kind="not-deployed")
        raise aws_exit(err, f"read the settings parameter {name}", settings)
    value = ((reply or {}).get("Parameter") or {}).get("Value")
    return parse_settings(value, name, getattr(settings, "cluster_id", None))


@dataclass
class Param:
    name: str
    default: str | None = None
    allowed_values: tuple | None = None
    allowed_pattern: str | None = None

    def problem(self, value: str) -> str | None:
        if self.allowed_values is not None and value not in self.allowed_values:
            return "allowed: " + ", ".join(self.allowed_values)
        if self.allowed_pattern:
            try:
                if not re.fullmatch(self.allowed_pattern, value):
                    return f"it does not match the document's pattern {self.allowed_pattern}"
            except re.error:
                return None  # AWS checks it again
        return None


@dataclass
class Step:
    name: str
    stage: str | None = None
    rev: str | None = None   # set for revision stages only
    finally_step: bool = False
    timeout: int | None = None
    kind: str | None = None

    @property
    def label(self) -> str:
        return step_label(self.name)


@dataclass
class Document:
    """A deployed PAI document at $DEFAULT: its parameters, steps and the revisions its steps carry."""

    key: str
    name: str
    parameters: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)
    release: int | None = None
    doc_rev: str | None = None
    status: str | None = None
    expected: dict = field(default_factory=dict)  # stage -> revision, as the document embeds it (PAI_EXPECT)
    setup_rev: str | None = None

    @property
    def revisions(self) -> dict:
        """The expected revision of each revision stage, in document order."""
        if self.expected:
            return dict(self.expected)
        return {s.stage: s.rev for s in self.steps if s.stage and s.rev}

    @property
    def finish(self) -> str | None:
        for step in self.steps:
            if step.finally_step:
                return step.name
        return self.steps[-1].name if self.steps else None

    def step_name(self, wanted) -> str | None:
        wanted = str(wanted or "").replace("_", "-")   # s90_verify, as Run Command shows it, is step s90-verify
        for step in self.steps:
            if wanted in (step.name, step.label):
                return step.name
        return None


# Identity lines of a rendered step: ``readonly PAI_STEP='s30-isaacsim' PAI_STEP_KIND='revision' PAI_STAGE='isaacsim'
# PAI_STAGE_REV='<16 hex>' ...``, and the document's runtime block (``PAI_RELEASE='3' PAI_DOC='setup' ...``,
# ``PAI_EXPECT='base=<rev> isaacsim=<rev> ...'``). Only lines that start with such an assignment are read.
_ASSIGN_LINE_RE = re.compile(r"^[ \t]*(?:readonly[ \t]+|declare[ \t]+-r[ \t]+|export[ \t]+)?PAI_[A-Z_]+=")
_ASSIGN_RE = re.compile(r"(?<![\w$])(PAI_[A-Z_]+)=(?:'([^'\n]*)'|\"([^\"\n]*)\"|([^\s'\";|&]*))")
_IDENTITY_KEYS = frozenset({"PAI_STEP", "PAI_STEP_KIND", "PAI_STAGE", "PAI_STAGE_REV", "PAI_DOC", "PAI_KIND",
                            "PAI_DOC_REV", "PAI_SETUP_REV", "PAI_RELEASE", "PAI_DESKTOP_RELEASE", "PAI_EXPECT"})


def _identity(script) -> dict:
    found = {}
    for line in str(script or "").splitlines():
        if not _ASSIGN_LINE_RE.match(line):
            continue
        for match in _ASSIGN_RE.finditer(line):
            key = match.group(1)
            if key in _IDENTITY_KEYS and key not in found:
                found[key] = next(g for g in match.groups()[1:] if g is not None)
    return found


def _expect(text) -> dict:
    """``base=<rev> isaacsim=<rev>`` -> {"base": "<rev>", ...} (valid pairs only)."""
    out = {}
    for pair in str(text or "").split():
        name, _, rev = pair.partition("=")
        if STAGE_RE.fullmatch(name) and REV_RE.fullmatch(rev):
            out[name] = rev
    return out


def step_label(name) -> str:
    match = re.fullmatch(r"s\d{2}-(.+)", str(name or ""))
    return match.group(1) if match else str(name or "")


def parse_document(key, name, content, status=None) -> Document:
    """Read the parameters and the per-step identity lines (PAI_STAGE, PAI_STAGE_REV, ...) of a document."""
    try:
        data = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise InstallExit(EXIT_EDH_ERROR, f"the document {name} is not a JSON Command document",
                          hint="Ask the PAI administrator to apply edh-on-aws/infra again.", kind="bad-document")
    parameters = {}
    raw_parameters = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
    for pname, spec in raw_parameters.items():
        if not isinstance(spec, dict):
            continue
        values = spec.get("allowedValues")
        parameters[str(pname)] = Param(
            str(pname), default=None if spec.get("default") is None else str(spec.get("default")),
            allowed_values=tuple(str(v) for v in values) if isinstance(values, list) else None,
            allowed_pattern=str(spec["allowedPattern"]) if isinstance(spec.get("allowedPattern"), str) else None)
    steps, release, doc_rev, setup_rev, expected = [], None, None, None, {}
    for raw in data.get("mainSteps") or []:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
            continue
        inputs = raw.get("inputs") if isinstance(raw.get("inputs"), dict) else {}
        script = inputs.get("runCommand")
        script = "\n".join(str(s) for s in script) if isinstance(script, list) else str(script or "")
        found = _identity(script)
        stage = found.get("PAI_STAGE") or None
        rev = found.get("PAI_STAGE_REV")
        kind = found.get("PAI_STEP_KIND") or None
        # A revision stage: PAI_STEP_KIND says so, or (older renderings) its PAI_STAGE_REV is a revision at all.
        revision = (kind == "revision") if kind else bool(rev and REV_RE.fullmatch(rev))
        # SSM step names use underscores (plugin s20_base); the CLI works with PAI step names (s20-base).
        steps.append(Step(step_name(raw["name"]), stage=stage if stage and STAGE_RE.fullmatch(stage) else None,
                          rev=rev if revision and rev and REV_RE.fullmatch(rev) else None,
                          finally_step=str(inputs.get("finallyStep")).lower() == "true" or kind == "finally",
                          timeout=_int_or_none(inputs.get("timeoutSeconds")), kind=kind))
        if release is None and (found.get("PAI_RELEASE") or found.get("PAI_DESKTOP_RELEASE")):
            release = _int_or_none(found.get("PAI_RELEASE") or found.get("PAI_DESKTOP_RELEASE"))
        if doc_rev is None and REV_RE.fullmatch(found.get("PAI_DOC_REV") or ""):
            doc_rev = found["PAI_DOC_REV"]
        if setup_rev is None and REV_RE.fullmatch(found.get("PAI_SETUP_REV") or ""):
            setup_rev = found["PAI_SETUP_REV"]
        if not expected and found.get("PAI_EXPECT"):
            expected = _expect(found["PAI_EXPECT"])
    if doc_rev is None:
        match = re.search(r"\b([0-9a-f]{16})\b", str(data.get("description") or ""))
        doc_rev = match.group(1) if match else None
    return Document(key, name, parameters, steps, release, doc_rev, status, expected, setup_rev)


def read_document(aws, sw, key) -> Document:
    name = sw.name(key)
    try:
        reply = aws.call("ssm", "get_document", Name=name, DocumentVersion=DOCUMENT_VERSION, DocumentFormat="JSON")
    except AwsError as err:
        raise aws_exit(err, f"read the document {name}", aws.run.settings)
    return parse_document(key, name, reply.get("Content"), reply.get("Status"))


def check_skew(run, sw, document):
    """Warn about differences between this CLI, the settings parameter and the deployed document."""
    kind = "addon" if document.key.startswith("addon-") else document.key
    unknown = sorted(set(document.parameters) - KNOWN_PARAMETERS.get(kind, set()))
    if unknown:
        run.warn(f"the deployed {document.key} document has parameters this pai CLI does not know "
                 f"({', '.join(unknown)}); they keep their defaults. Update the pai CLI.")
    if document.status and document.status != "Active":
        run.warn(f"the document {document.name} is {document.status}, not Active")
    if document.release is not None and sw.min_release is not None and document.release < sw.min_release:
        raise InstallExit(EXIT_EDH_ERROR, f"the default version of {document.name} is release {document.release}, "
                          f"below the release floor {sw.min_release}: the desktop would refuse it",
                          hint="The PAI administrator's update of edh-on-aws/infra is incomplete; retry later or ask "
                               "them to apply it again.", kind="version-skew")
    if document.key == "setup":
        if document.release is not None and sw.release is not None and document.release != sw.release:
            run.warn(f"the setup document is release {document.release} while the settings parameter says "
                     f"{sw.release}: an update may be in progress")
        revision = document.setup_rev or document.doc_rev
        if revision and sw.setup_revision and revision != sw.setup_revision:
            run.warn("the setup document's revision differs from the settings parameter: an update may be in "
                     "progress")


def build_parameters(run, document, wanted, explicit) -> dict:
    """SendCommand parameters: only those the deployed document declares, each checked against its pattern.

    ``explicit`` names the parameters the user asked for on purpose: if the document lacks one, the command
    stops instead of silently doing less."""
    params, missing = {}, []
    for pname, value in wanted.items():
        spec = document.parameters.get(pname)
        if spec is None:
            if pname == "RunId":
                raise InstallExit(EXIT_EDH_ERROR, f"the deployed {document.key} document has no RunId parameter",
                                  hint="Update the pai CLI or ask the PAI administrator to apply the current "
                                       "edh-on-aws/infra.", kind="version-skew")
            if pname in explicit:
                raise InstallExit(EXIT_USAGE, f"the deployed {document.key} document has no {pname} parameter, so "
                                  f"{explicit[pname]} cannot be applied",
                                  hint="Ask the PAI administrator to apply the current edh-on-aws/infra.",
                                  kind="version-skew")
            missing.append(pname)
            continue
        problem = spec.problem(value)
        if problem:
            raise InstallExit(EXIT_USAGE, f"{pname}={value!r} is not accepted by the deployed {document.key} "
                              f"document ({problem})", kind="invalid")
        params[pname] = [value]
    if missing:
        run.warn(f"the deployed {document.key} document has no {', '.join(missing)} parameter; this pai CLI does "
                 "not send it (version skew between the CLI and the documents)")
    return params


# ---------------------------------------------------------------------------------------------------------
# The desktop: from the caller's own EDH list (and, on a desktop, its instance metadata)
# ---------------------------------------------------------------------------------------------------------

def _read_imds(timeout: float = 1.0) -> dict | None:
    """This instance's id, Region and EDH tags from IMDSv2, or None off EC2. Proxies are bypassed."""
    if not sys.platform.startswith("linux"):
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        request = urllib.request.Request(f"{IMDS}/api/token", method="PUT",
                                         headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        token = opener.open(request, timeout=timeout).read().decode()
    except (OSError, ValueError):
        return None
    out = {}
    for key, path in (("instance_id", "meta-data/instance-id"), ("region", "meta-data/placement/region"),
                      ("cluster_id", "meta-data/tags/instance/edh:ClusterId"),
                      ("node_type", "meta-data/tags/instance/edh:NodeType"),
                      ("session_uuid", "meta-data/tags/instance/edh:DCVSessionUUID")):
        try:
            request = urllib.request.Request(f"{IMDS}/{path}", headers={"X-aws-ec2-metadata-token": token})
            out[key] = opener.open(request, timeout=timeout).read().decode().strip()[:128]
        except (OSError, ValueError):
            out[key] = None
    return out


def this_desktop(run) -> dict | None:
    """The EDH desktop this command runs on ({instance_id, region, cluster_id, session_uuid}), or None."""
    if "imds" in run.obj:
        info = run.obj["imds"]
    else:
        info = _read_imds()
        run.obj["imds"] = info
    if not isinstance(info, dict) or info.get("node_type") != "dcv_node":
        return None
    if not INSTANCE_ID_RE.fullmatch(str(info.get("instance_id") or "")):
        return None
    if not _desktop.UUID_RE.fullmatch(str(info.get("session_uuid") or "")):
        return None
    region = info.get("region")
    return {"instance_id": info["instance_id"], "cluster_id": info.get("cluster_id"),
            "session_uuid": info["session_uuid"], "region": region if REGION_RE.fullmatch(str(region or "")) else None}


@dataclass
class Target:
    raw: dict
    here: dict | None = None  # set when the command runs on this desktop

    @property
    def name(self) -> str:
        return str(self.raw.get("session_name") or "")

    @property
    def uuid(self) -> str:
        return str(self.raw.get("session_uuid") or "")

    @property
    def instance_id(self) -> str | None:
        value = str(self.raw.get("instance_id") or "")
        return value if INSTANCE_ID_RE.fullmatch(value) else None

    def ref(self) -> dict:
        return {"name": self.name, "uuid": self.uuid}


def resolve_target(run, name, uuid) -> Target:
    """NAME, --uuid, or (on a desktop, with neither) this desktop: always from the caller's own EDH list."""
    here = None
    if not name and not uuid:
        here = this_desktop(run)
        if here is None:
            raise Exit(EXIT_USAGE, "name the desktop: NAME or --uuid UUID",
                       hint="On an EDH desktop the command finds the desktop it runs on; elsewhere, see "
                            "`pai edh desktop list`.")
        cluster = getattr(run.settings, "cluster_id", None)
        if cluster and here.get("cluster_id") and here["cluster_id"] != cluster:
            raise Exit(EXIT_NOT_FOUND, "this desktop belongs to another EDH cluster than the one you signed in to",
                       hint="Pass NAME, or sign in to this desktop's cluster with `pai edh login`.")
        uuid = here["session_uuid"]
        try:
            raw = _desktop.resolve_desktop(run, None, uuid)
        except Exit as exc:
            if exc.code == EXIT_NOT_FOUND:
                raise Exit(EXIT_NOT_FOUND, "this desktop is not one of your EDH desktops",
                           hint="The CLI acts only on your own desktops; see `pai edh desktop list`.")
            raise
        if raw.get("instance_id") and raw.get("instance_id") != here["instance_id"]:
            raise Exit(EXIT_NOT_FOUND, "EDH lists this desktop with another instance; nothing was sent")
    else:
        raw = _desktop.resolve_desktop(run, name, uuid)
    owner = raw.get("session_owner")
    try:
        user = run.user
    except Exit:
        user = None
    if owner and user and str(owner).lower() != str(user).lower():
        raise Exit(EXIT_NOT_FOUND, "EDH lists this desktop for another owner; nothing was sent")
    os_family = str(raw.get("os_family") or "linux").lower()
    if os_family != "linux":
        raise InstallExit(EXIT_USAGE, f"{raw.get('session_name')} is a {os_family} desktop; PAI desktop software "
                          "needs Ubuntu 24.04 x86_64", kind="unsupported-desktop")
    base_os = raw.get("instance_base_os")
    if base_os and base_os != "ubuntu2404":
        raise InstallExit(EXIT_USAGE, f"{raw.get('session_name')} runs {sanitize(base_os, 40)}; PAI desktop software "
                          "needs Ubuntu 24.04 x86_64 (EDH's ubuntu2404 stacks)", kind="unsupported-desktop")
    arch = raw.get("ami_arch")
    if arch and arch != "x86_64":
        raise InstallExit(EXIT_USAGE, f"{raw.get('session_name')} is {sanitize(arch, 20)}; PAI desktop software needs "
                          "x86_64", kind="unsupported-desktop")
    return Target(raw, here)


def refresh(run, target) -> Target:
    """The desktop's current record from the caller's own list (by uuid)."""
    desktops = _desktop.list_desktops(run, uuid=target.uuid)
    raw = desktops.get(target.uuid)
    if not raw:
        raise Exit(EXIT_NOT_FOUND, f"desktop {target.name} is no longer one of your active desktops")
    return Target(raw, target.here)


def wait_instance_id(run, target, limit=INSTANCE_ID_WAIT) -> Target:
    """EDH fills instance_id about a minute after a launch."""
    started = _now()
    while target.instance_id is None:
        if _now() - started >= limit:
            raise Exit(EXIT_CONFLICT, f"EDH reports no instance for {target.name} yet",
                       hint=f"Wait a minute, then retry: pai edh desktop install {target.name}")
        _sleep(15)
        target = refresh(run, target)
    return target


def ensure_running(run, target, start, yes, dry_run) -> tuple:
    """(target, started): a running desktop, starting a stopped one with --start or on request."""
    sid = target.uuid
    live = _desktop.live_state(run, sid)
    state = live.get("state") or target.raw.get("session_state")
    label = target.name
    if state == "running":
        return target, False
    if state in ("pending", "placing"):
        if dry_run:
            raise InstallExit(EXIT_CONFLICT, f"{label} is {state}; the plan needs a running desktop",
                              hint=f"pai edh desktop wait {label}", kind="desktop-state")
        run.note(f"{label} is {state}; waiting until it runs.")
        _desktop.wait_for(run, target.raw, "running", 1800, _desktop.DEFAULT_POLL_SECONDS)
        return _confirmed_running(refresh(run, target)), True
    if state != "stopped":
        raise InstallExit(EXIT_CONFLICT, f"{label} is {state}; the installation needs a running desktop",
                          hint=f"pai edh desktop show {label}", kind="desktop-state")
    if dry_run:
        raise InstallExit(EXIT_CONFLICT, f"{label} is stopped; a real run would " +
                          ("start it first (--start)" if start else "need --start or `pai edh desktop start`"),
                          hint=f"pai edh desktop start {label} --wait", kind="desktop-state")
    if start:
        try:
            _desktop._start(run, None, sid, True, "30m", False, True)
        except Exit as exc:
            if exc.code == EXIT_EDH_ERROR and "capacity" in str(exc.message).lower():
                exc.hint = (f"Start it with `pai edh desktop start {label} --wait`, which offers the capacity "
                            "fallback, then install again.")
            raise
    elif _interactive() and not run.json:
        _desktop._start(run, None, sid, True, "30m", True, yes)
    else:
        raise InstallExit(EXIT_CONFLICT, f"{label} is stopped",
                          hint=f"Add --start, or start it first: pai edh desktop start {label} --wait",
                          kind="desktop-state")
    return _confirmed_running(refresh(run, target)), True


def _confirmed_running(target) -> Target:
    """EDH's list can lag behind its session state right after a start; the state was just confirmed."""
    target.raw["session_state"] = "running"
    return target


def ensure_agent(run, target, just_started) -> None:
    """EDH's view of the desktop's SSM Agent: Online, or a short wait. The desktop enforces the real checks."""
    started = _now()
    limit = AGENT_WAIT if just_started else AGENT_POLL * 2
    noted = False
    while True:
        live = _desktop.live_state(run, target.uuid)
        ping = str(live.get("ssm_ping") or target.raw.get("ssm_ping_status") or "Unknown")
        if ping == "Online":
            return
        if _now() - started >= limit:
            raise InstallExit(EXIT_CONFLICT, f"the SSM Agent of {target.name} is {sanitize(ping, 30)}, not Online",
                              hint="Wait a minute, or start the desktop. If it persists, check the desktop's egress "
                                   "to the SSM endpoints (NAT or VPC endpoints).", kind="agent-offline")
        if not noted:
            run.note(f"Waiting for the SSM Agent on {target.name} (EDH reports {sanitize(ping, 30)}).")
            noted = True
        _sleep(AGENT_POLL)


def _schedule_warning(run, target):
    """Idle stop may interrupt a long first install: on-demand desktops, or workday desktops outside the window."""
    preset = _desktop.preset_of(target.raw.get("schedule"))
    if preset == "on-demand":
        run.warn(f"{target.name} is on-demand: EDH may stop it once it is idle (no DCV connection) during long "
                 "downloads; the next install resumes. Stay connected, or use `pai edh desktop schedule "
                 f"{target.name} workday`.")
    elif preset == "workday":
        days = _desktop.parse_schedule(target.raw.get("schedule")) or {}
        now = _utcnow()
        try:  # EDH's schedules are in cluster time (UTC unless edh.scheduleTimezone says otherwise)
            from zoneinfo import ZoneInfo

            now = now.astimezone(ZoneInfo(_desktop.cluster_tz(run.settings)))
        except Exception:  # noqa: BLE001 - no time zone data: UTC, EDH's own default
            pass
        today = days.get(_desktop.DAYS[now.weekday()]) or {}
        minute = now.hour * 60 + now.minute
        if not (int(today.get("start") or 0) <= minute < int(today.get("stop") or 0)):
            run.warn(f"{target.name} is outside its workday window: EDH may stop it once it is idle (no DCV "
                     "connection) during long downloads; the next install resumes.")


# ---------------------------------------------------------------------------------------------------------
# Run Command on one desktop
# ---------------------------------------------------------------------------------------------------------

def new_run_id() -> str:
    return f"pai-{_utcnow():%Y%m%d%H%M%S}-{secrets.token_hex(3)}"


def _iso(value) -> str | None:
    if isinstance(value, datetime):
        return format_time(value if value.tzinfo else value.replace(tzinfo=timezone.utc))
    if isinstance(value, str) and value:
        return sanitize(value, 40)
    return None


def _seconds(start, end) -> int | None:
    if isinstance(start, datetime) and isinstance(end, datetime):
        return max(0, int((end - start).total_seconds()))
    return None


def duration_text(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s" if seconds % 60 else f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


def _clock(value) -> str:
    if isinstance(value, datetime):
        value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return value.astimezone().strftime("%H:%M:%S")
    return _utcnow().astimezone().strftime("%H:%M:%S")


PLUGIN_LABELS = {"Pending": "waiting", "InProgress": "running", "Success": "ok", "Failed": "failed",
                 "TimedOut": "timed out", "Cancelled": "cancelled", "Cancelling": "cancelling", "Delayed": "waiting"}
THROTTLED = object()  # Desk.invocation: AWS throttled the read


def step_name(plugin) -> str:
    """The PAI step of a Run Command plugin: SSM step names use underscores (plugin s20_base is step s20-base)."""
    return str(plugin or "").replace("_", "-")


def plugin_name(step: str) -> str:
    """The Run Command plugin (SSM step name) of a PAI step."""
    return str(step).replace("-", "_")


def plugin_label(step) -> str:
    if str(step.get("status_details") or "").lower() == "skipped":
        return "skipped"
    return PLUGIN_LABELS.get(step["status"], str(step["status"]).lower())


@dataclass
class Outcome:
    """The end (or the current state) of one PAI command on the desktop."""

    command_id: str
    key: str
    run_id: str
    status: str = "Pending"
    details: str = ""
    steps: list = field(default_factory=list)
    started: bool = False
    raw: dict = field(default_factory=dict)

    @property
    def final(self) -> bool:
        return self.status in FINAL

    def view(self) -> list:
        return [{k: s.get(k) for k in ("name", "status", "status_details", "rc", "started_at", "ended_at")}
                for s in self.steps]


class Desk:
    """PAI commands on one desktop, with the caller's own AWS identity."""

    def __init__(self, run, target, aws, sw):
        self.run, self.target, self.aws, self.sw = run, target, aws, sw
        self.iid = target.instance_id
        self.reads = sw.run_command_reads
        self.logs_ok = True
        self.documents = {}
        self._status_value = None
        self._status_sent = None
        self.sent = []  # (key, command_id, run_id) of every command this invocation sent
        # Commands that SSM still shows as running but that the desktop does not run (cut by a stop or a reboot of
        # the desktop; SSM ends them only at their total timeout): not counted as in flight.
        self.gone = set()

    # -- documents -----------------------------------------------------------------------------------------

    def document(self, key) -> Document:
        if key not in self.documents:
            self.documents[key] = read_document(self.aws, self.sw, key)
        return self.documents[key]

    # -- reads ---------------------------------------------------------------------------------------------

    def _reads_denied(self, err):
        if err.denied and self.reads:
            self.reads = False
            self.run.warn("your AWS identity may not read the Run Command history; following the run through the "
                          f"PAI log group {self.sw.log_group} only ({CAVEAT_LOGS})")
            return True
        return False

    def commands(self, executing=True, document=None, limit_pages=3) -> list | None:
        """PAI commands on this instance (newest first), or None when the history cannot be read."""
        if not self.reads:
            return None
        filters = [{"key": "ExecutionStage", "value": "Executing"}] if executing else []
        if document:
            filters.append({"key": "DocumentName", "value": self.sw.name(document)})
        kwargs = {"InstanceId": self.iid, "MaxResults": 50}
        if filters:
            kwargs["Filters"] = filters
        out = []
        for _ in range(limit_pages):
            try:
                reply = self.aws.call("ssm", "list_commands", **kwargs)
            except AwsError as err:
                if self._reads_denied(err):
                    return None
                raise aws_exit(err, "read the Run Command history", self.run.settings)
            for command in reply.get("Commands") or []:
                key = self.sw.key_of(command.get("DocumentName"))
                if key is None or self.iid not in (command.get("InstanceIds") or [self.iid]):
                    continue
                run_ids = (command.get("Parameters") or {}).get("RunId") or [""]
                out.append({"command_id": sanitize(command.get("CommandId"), 40), "key": key,
                            "status": sanitize(command.get("Status"), 30),
                            "status_details": sanitize(command.get("StatusDetails"), 60),
                            "run_id": sanitize(run_ids[0], 64), "requested": command.get("RequestedDateTime"),
                            "comment": sanitize(command.get("Comment"), 100)})
            token = reply.get("NextToken")
            if not token:
                break
            kwargs["NextToken"] = token
        out.sort(key=lambda c: c["requested"] if isinstance(c["requested"], datetime) else
                 datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return out

    def in_flight(self) -> list | None:
        running = self.commands(executing=True)
        return None if running is None else [c for c in running if c["command_id"] not in self.gone]

    def on_desktop(self, command, status) -> bool | None:
        """Whether the desktop itself runs (or queues) this PAI command: True, False, or None when unknown.
        A command that SSM has not delivered yet is not on the desktop, but it will be."""
        if command.get("status") == "Pending":
            return True
        if status is None or not command.get("run_id"):
            return None
        job = _dict(status.get("job"))
        if job.get("run") == command["run_id"]:
            return job.get("stale") is not True
        return any(_dict(q).get("run") == command["run_id"] for q in status.get("queue") or [])

    def check_capacity(self, key, in_flight=None) -> None:
        """At most MAX_IN_FLIGHT PAI commands per desktop (a cancel may be a third)."""
        if key == "cancel":
            return
        running = self.in_flight() if in_flight is None else in_flight
        if running is None:
            return  # unknown here; the desktop refuses a third PAI job by itself
        if len(running) >= MAX_IN_FLIGHT:
            jobs = ", ".join(f"{c['key']} {c['run_id'] or c['command_id']} ({c['status']})" for c in running)
            raise InstallExit(EXIT_CONFLICT, f"{self.target.name} is busy: {jobs}",
                              hint=f"Wait for them (pai edh desktop install {self.target.name} --status --follow) or "
                                   f"stop one (--cancel).", kind="desktop-busy",
                              data={"desktop": self.target.ref(), "in_flight": running})

    def invocation(self, command_id, throttle_ok=False):
        """The invocation on this instance with its steps; None while SSM does not show it yet (or when the history
        cannot be read); THROTTLED when AWS throttled the read and ``throttle_ok`` is set."""
        try:
            reply = self.aws.call("ssm", "list_command_invocations", CommandId=command_id, InstanceId=self.iid,
                                  Details=True)
        except AwsError as err:
            if err.code == "InvocationDoesNotExist":
                return None
            if self._reads_denied(err):
                return None
            if err.throttled and throttle_ok:
                return THROTTLED
            raise aws_exit(err, "read the run's state", self.run.settings)
        items = reply.get("CommandInvocations") or []
        if not items:
            return None
        item = items[0]
        steps = []
        for plugin in item.get("CommandPlugins") or []:
            start, end = plugin.get("ResponseStartDateTime"), plugin.get("ResponseFinishDateTime")
            rc = plugin.get("ResponseCode")
            steps.append({"name": sanitize(step_name(plugin.get("Name")), 60), "status": sanitize(plugin.get("Status"), 30),
                          "status_details": sanitize(plugin.get("StatusDetails"), 60),
                          "rc": rc if isinstance(rc, int) and not isinstance(rc, bool) else None,
                          "started_at": _iso(start) if plugin.get("Status") != "Pending" else None,
                          "ended_at": _iso(end) if plugin.get("Status") in FINAL else None,
                          "seconds": _seconds(start, end) if plugin.get("Status") in FINAL else None,
                          "_start": start, "output": plugin.get("Output")})
        started = any(s["status"] not in ("Pending", "") for s in steps)
        return Outcome(command_id, "", "", status=sanitize(item.get("Status"), 30) or "Pending",
                       details=sanitize(item.get("StatusDetails"), 60), steps=steps, started=started, raw=item)

    def output(self, command_id, step=None) -> str:
        """A step's standard output (24,000 characters from Run Command, else the PAI log group)."""
        if self.reads:
            kwargs = {"CommandId": command_id, "InstanceId": self.iid}
            if step:
                kwargs["PluginName"] = plugin_name(step)
            try:
                return str(self.aws.call("ssm", "get_command_invocation", **kwargs).get("StandardOutputContent")
                           or "")
            except AwsError as err:
                if not self._reads_denied(err) and err.code not in ("InvocationDoesNotExist", "InvalidPluginName"):
                    raise aws_exit(err, "read the command output", self.run.settings)
        if not step:  # a one-step document: its one stream
            steps = self.log_steps(command_id)
            step = steps[0] if steps else None
        return "\n".join(self.log_tail(command_id, step, limit=1000)[0])

    # -- the PAI log group -----------------------------------------------------------------------------------

    def stream(self, command_id, step) -> str:
        return f"{command_id}/{self.iid}/{plugin_name(step)}/stdout"

    def log_tail(self, command_id, step, limit=TAIL_LINES, token=None) -> tuple:
        """(lines, next token) of a step's stdout stream; ([], token) when there is none (yet)."""
        if not self.logs_ok or not step:
            return [], token
        kwargs = {"logGroupName": self.sw.log_group, "logStreamName": self.stream(command_id, step),
                  "limit": min(max(int(limit), 1), 10000)}
        if token:
            kwargs.update(nextToken=token, startFromHead=True)
        try:
            reply = self.aws.call("logs", "get_log_events", **kwargs)
        except AwsError as err:
            if err.code == "ResourceNotFoundException":
                return [], token
            if err.denied:
                self.logs_ok = False
                self.run.warn(f"your AWS identity may not read the PAI log group {self.sw.log_group}; step logs and "
                              "progress are not shown")
                return [], token
            if err.throttled:
                return [], token
            raise aws_exit(err, "read the PAI log group", self.run.settings)
        lines = []
        for event in reply.get("events") or []:
            lines.extend(sanitize(event.get("message")).split("\n"))
        return [line for line in lines if line.strip()], reply.get("nextForwardToken") or token

    def log_steps(self, command_id) -> list:
        """Step names that have a stdout stream for this command in the PAI log group."""
        if not self.logs_ok:
            return []
        prefix = f"{command_id}/{self.iid}/"
        try:
            reply = self.aws.call("logs", "describe_log_streams", logGroupName=self.sw.log_group,
                                  logStreamNamePrefix=prefix, limit=50)
        except AwsError as err:
            if err.denied:
                self.logs_ok = False
                return []
            if err.code == "ResourceNotFoundException" or err.throttled:
                return []
            raise aws_exit(err, "read the PAI log group", self.run.settings)
        steps = []
        for item in reply.get("logStreams") or []:
            name = str(item.get("logStreamName") or "")
            if name.startswith(prefix) and name.endswith("/stdout"):
                step = step_name(name[len(prefix):-len("/stdout")])
                if STEP_RE.fullmatch(step):
                    steps.append(step)
        return sorted(set(steps))

    # -- sending -------------------------------------------------------------------------------------------

    def send(self, key, parameters, run_id, revision=None) -> str:
        """SendCommand: the named document at $DEFAULT, this instance only, output to the PAI log group.

        SendCommand has no idempotency token, so a retry after a lost answer would start a second command of the
        same run. It is therefore sent without botocore's retries. A throttled request (refused by SSM) is sent
        again after a pause; after a network or server error the Run Command history is read for this run (its
        Comment and RunId) first, and the request goes out again only when SSM shows no such command. When the
        history cannot be read, the command stops and says to check the status. (The desktop also refuses a
        second command of a run that is still alive, with exit 73.)"""
        request = self.request(key, parameters, run_id, revision)
        action = f"run the PAI document {key} on {self.target.name}"
        since = _utcnow()
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                reply = self.aws.call("ssm", "send_command", once=True, **request)
                break
            except AwsError as err:
                if attempt == SEND_ATTEMPTS or not (err.throttled or err.code in _MAYBE_DONE):
                    raise aws_exit(err, action, self.run.settings)
                if err.code in _MAYBE_DONE:
                    found = self.find_sent(key, run_id, since)
                    if found:
                        self.sent.append((key, found, run_id))
                        return found
                    if found is None:
                        raise InstallExit(EXIT_TRANSPORT, f"SSM did not answer the request to {action}, and the Run "
                                          "Command history cannot be read to tell whether it started",
                                          hint=f"Check first: pai edh desktop install {self.target.name} --status "
                                               "(it shows a running PAI job); then send the command again.",
                                          kind="send-unknown", data={"desktop": self.target.ref(), "run_id": run_id})
                _sleep(5 * 2 ** (attempt - 1))
        command_id = str(((reply or {}).get("Command") or {}).get("CommandId") or "")
        if not COMMAND_ID_RE.fullmatch(command_id):
            raise InstallExit(EXIT_EDH_ERROR, "SSM did not return a command id", kind="aws-error")
        self.sent.append((key, command_id, run_id))
        return command_id

    def find_sent(self, key, run_id, since):
        """The command that an unanswered SendCommand of this run started: its id; False when SSM shows none (after
        a short wait: the history is eventually consistent); None when the history cannot be read."""
        if not self.reads:
            return None
        # Five minutes back covers a clock skew that SigV4 still accepts; the run id makes the match exact.
        after = (since - timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
        marker, answered = f"pai edh install {run_id} ", False
        for lookup in range(SEND_LOOKUPS):
            if lookup:
                _sleep(10)
            try:
                reply = self.aws.call("ssm", "list_commands", InstanceId=self.iid, MaxResults=20,
                                      Filters=[{"key": "DocumentName", "value": self.sw.name(key)},
                                               {"key": "InvokedAfter", "value": after}])
            except AwsError as err:
                if self._reads_denied(err):
                    return None
                if err.throttled or err.code in _MAYBE_DONE:
                    continue
                raise aws_exit(err, "read the Run Command history", self.run.settings)
            answered = True
            for command in reply.get("Commands") or []:
                run_ids = (command.get("Parameters") or {}).get("RunId") or []
                command_id = str(command.get("CommandId") or "")
                if (str(command.get("Comment") or "").startswith(marker) or run_id in run_ids) \
                        and COMMAND_ID_RE.fullmatch(command_id):
                    return command_id
        return False if answered else None

    def request(self, key, parameters, run_id, revision=None) -> dict:
        tag = f"{key}@{revision}" if revision else key
        comment = f"pai edh install {run_id} {tag}"[:100]
        return {"DocumentName": self.sw.name(key), "DocumentVersion": DOCUMENT_VERSION, "InstanceIds": [self.iid],
                "MaxConcurrency": "1", "MaxErrors": "0", "TimeoutSeconds": self.sw.delivery(key),
                "Comment": comment, "Parameters": parameters,
                "CloudWatchOutputConfig": {"CloudWatchLogGroupName": self.sw.log_group,
                                           "CloudWatchOutputEnabled": True}}

    # -- op documents ----------------------------------------------------------------------------------------

    def wait_op(self, command_id, limit=OP_RESULT_WAIT) -> Outcome | None:
        """Poll a short op command to its end; None when it did not end in time (or cannot be read)."""
        started = _now()
        while True:
            outcome = self.invocation(command_id) if self.reads else None
            if outcome is not None and outcome.final:
                return outcome
            if not self.reads:
                return None
            if _now() - started >= limit:
                return outcome
            _sleep(OP_POLL)

    def op(self, key, parameters, run_id=None) -> tuple:
        """Send an op document and return (outcome or None, its standard output)."""
        document = self.document(key)
        params = build_parameters(self.run, document, parameters, {})
        command_id = self.send(key, params, run_id or new_run_id())
        if self.reads:
            outcome = self.wait_op(command_id)
            if outcome is None or not outcome.final:
                return outcome, ""
            if outcome.status != "Success":
                return outcome, self.output(command_id) if outcome.started else ""
            return outcome, self.output(command_id)
        # Without Run Command reads: the output arrives in the PAI log group.
        started = _now()
        while _now() - started < OP_RESULT_WAIT:
            steps = self.log_steps(command_id)
            if steps:
                text = "\n".join(self.log_tail(command_id, steps[0], limit=1000)[0])
                if text.strip():
                    return None, text
            _sleep(OP_POLL * 2)
        return None, ""

    def status(self, *, allow_busy=False, fresh=False) -> dict | None:
        """The desktop's status (one JSON line from the status document), or None when the desktop did not
        answer. Sent at most once a minute per desktop: a status command that this or another pai process sent
        less than a minute ago is reused; with ``fresh`` the call waits for the minute instead."""
        if self._status_sent is not None and _now() - self._status_sent < STATUS_MIN_INTERVAL:
            if not fresh:
                return self._status_value
            _sleep(STATUS_MIN_INTERVAL - (_now() - self._status_sent))
        recent = None if fresh else self._recent_status()
        if recent is not None:
            self._status_sent, self._status_value = _now(), recent
            return recent
        running = self.in_flight()
        if not allow_busy:
            self.check_capacity("status", running)
        outcome, text = self.op("status", {})
        self._status_sent = _now()
        if outcome is not None and outcome.status != "Success":
            if outcome.details == "AccessDenied":
                raise InstallExit(EXIT_AUTH, f"your AWS identity may not run PAI documents on {self.target.name}",
                                  hint=aws_exit(AwsError("AccessDenied", "", "SendCommand"), "").hint,
                                  kind="access-denied")
            # The status document ran and refused (wrong target, retired version, unreadable settings, old agent):
            # that is an answer, with the desktop's own reason. Only a command that never ran is silence.
            refused = op_exit("status", self.target, outcome, text)
            if refused is not None:
                raise refused
            self._status_value = None
            return None
        reason, rc = op_refusal(text)
        if rc is not None:  # read from the PAI log group (no Run Command reads): the same refusal line
            raise op_refused("status", self.target, rc, reason)
        status = parse_status(text)
        if status is None and text.strip():
            raise InstallExit(EXIT_EDH_ERROR, "the status document returned no status line",
                              hint="Ask the PAI administrator to check the deployed documents.", kind="bad-status")
        self._status_value = status
        return status

    def _recent_status(self) -> dict | None:
        if not self.reads:
            return None
        since = (_utcnow() - timedelta(seconds=STATUS_MIN_INTERVAL)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            reply = self.aws.call("ssm", "list_commands", InstanceId=self.iid, MaxResults=5,
                                  Filters=[{"key": "DocumentName", "value": self.sw.name("status")},
                                           {"key": "InvokedAfter", "value": since}])
        except AwsError as err:
            if self._reads_denied(err):
                return None
            raise aws_exit(err, "read the Run Command history", self.run.settings)
        for command in reply.get("Commands") or []:
            if command.get("Status") == "Success" and command.get("CommandId"):
                status = parse_status(self.output(command["CommandId"]))
                if status is not None:
                    return status
        return None


def parse_status(text) -> dict | None:
    """The status document's JSON line (schema pai.desktop.status/1), sanitized; None when there is none."""
    for value in _json_lines(text):
        if str(value.get("schema") or "").startswith(STATUS_SCHEMA_PREFIX):
            return sanitize_obj(value)
    return None


def parse_summary(text) -> dict | None:
    """The finish step's summary JSON line: run, result, per-stage results, failed step, reason, next steps."""
    for value in _json_lines(text):
        schema = str(value.get("schema") or "")
        if (value.get("pai") == "desktop-finish" or schema.startswith(SUMMARY_SCHEMA_PREFIX)
                or (not schema and isinstance(value.get("stages"), dict))):
            value = sanitize_obj(value)
            stages = {}
            for stage, result in _dict(value.get("stages")).items():
                if isinstance(result, dict):
                    result = result.get("result") or result.get("state")
                stages[stage] = str(result or "")
            nxt = value.get("next")
            nxt = [nxt] if isinstance(nxt, str) and nxt else (nxt if isinstance(nxt, list) else [])
            return {"run": value.get("run"), "result": value.get("result"), "stages": stages,
                    "failed_step": value.get("failed_step") or None, "reason": value.get("reason") or None,
                    "duration_s": value.get("duration_s"), "next": [str(n) for n in nxt][:10]}
    return None


# ---------------------------------------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------------------------------------

def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def edh_state(status) -> str:
    """EDH's bootstrap state in a status line: done, waiting, or another value ("" when absent)."""
    edh = _dict((status or {}).get("edh"))
    return str(edh.get("state") or edh.get("bootstrap") or "")


SUCCESS_RESULTS = ("ok", "done")


def plan(sw, setup, status, selected, repair) -> list:
    """What the setup will do with each stage, from the expected revisions (the deployed document) and the
    installed ones (the desktop's status)."""
    expected = dict(setup.revisions) if setup else {}
    stages_status = _dict((status or {}).get("stages"))
    for stage, entry in stages_status.items():
        if stage not in expected and isinstance(entry, dict) and REV_RE.fullmatch(str(entry.get("expected") or "")):
            expected[stage] = entry["expected"]
    order = list(setup.revisions) if setup else []
    order += [s for s in (sw.stages or STAGES) if s not in order]
    order += [s for s in expected if s not in order]
    gpu = _dict((status or {}).get("gpu"))
    no_gpu = gpu.get("present") is False
    rows = []
    for stage in order:
        entry = _dict(stages_status.get(stage))
        installed = str(entry.get("installed") or "")
        state = str(entry.get("state") or "")
        want = expected.get(stage)
        size = sw.estimates.get(stage)
        if selected and stage not in selected:
            action, reason = "skip", "not selected (--stages)"
        elif no_gpu and stage in GPU_STAGES:
            action, reason = "not-run", "no NVIDIA GPU"
        elif repair:
            action, reason = "run", "repair"
        elif status is None:
            action, reason = "run", "unknown (no status)"
        elif state == "failed":
            action, reason = "run", "failed earlier"
        elif not installed:
            action, reason = "run", "not installed"
        elif want and installed != want:
            action, reason = "run", "out of date"
        else:
            action, reason = "skip", "up to date"
        row = {"stage": stage, "action": action, "reason": reason, "expected": want, "installed": installed or None}
        if action == "run" and size and reason in ("not installed", "out of date", "repair"):
            row["download_gb"] = size
        rows.append(row)
    return rows


def plan_lines(rows) -> list:
    lines = []
    for row in rows:
        verb = {"run": "will run", "skip": "up to date" if row["reason"] == "up to date" else "skipped",
                "not-run": "not run"}.get(row["action"], row["action"])
        reason = "" if row["reason"] == "up to date" else row["reason"]
        if row.get("download_gb"):
            reason += f" (download about {row['download_gb']:g} GB)"
        lines.append(f"  {row['stage']:<11} {verb:<11} {reason}".rstrip())
    return lines


def status_lines(target, status) -> list:
    """One-line summaries of the EDH bootstrap, the driver, the kernel guard and the disk."""
    edh = _dict(status.get("edh"))
    gpu = _dict(status.get("gpu"))
    kernel = _dict(status.get("kernel"))
    disk = _dict(status.get("disk"))
    parts = []
    boot = edh_state(status) or "unknown"
    parts.append("EDH setup on the desktop: " + ("finished." if boot == "done" else
                                                 f"{boot}" + (f" ({edh.get('reason')})." if edh.get("reason") else ".")))
    if gpu.get("present") is False:
        parts.append("No NVIDIA GPU.")
    elif gpu:
        verdict = "ok" if gpu.get("ok") else "NOT OK"
        parts.append(f"GPU driver {gpu.get('driver') or 'missing'} (PAI needs {gpu.get('min_major', '?')} or newer): "
                     f"{verdict}.")
    guard = str(kernel.get("guard") or "")
    if kernel.get("ok") is False or (guard and guard != "ok"):
        parts.append("Kernel guard: NOT OK" + (f" ({guard})." if guard and guard not in ("fail", "failed") else
                                               " (a newer kernel is installed than the one running)."))
    if disk.get("root_free_gb") is not None:
        cache = f" (your caches {disk['owner_cache_gb']} GB)" if disk.get("owner_cache_gb") is not None else ""
        parts.append(f"Free disk: {disk['root_free_gb']} GB{cache}.")
    return ["  ".join(parts)]


# ---------------------------------------------------------------------------------------------------------
# Watching a command
# ---------------------------------------------------------------------------------------------------------

PROGRESS_RE = re.compile(r"PAI-PROGRESS\s+(?P<stage>[a-z0-9-]{1,30})\s+(?P<done>\d+(?:\.\d+)?)/"
                         r"(?P<total>\d+(?:\.\d+)?)\s+(?P<unit>[A-Za-z%]{1,12})(?:\s+(?P<text>.{0,200}))?$")


def watch(desk, command_id, key, run_id, limit_s) -> Outcome:
    """Follow one PAI command to its end: step changes from Run Command, progress lines from the PAI log group.
    Ctrl-C detaches (the run continues on the desktop)."""
    if not desk.reads:
        return watch_logs(desk, command_id, key, run_id, limit_s)
    run = desk.run
    started = _now()
    seen, tokens, progress = {}, {}, {}
    throttled = 0
    outcome = None
    while True:
        found = desk.invocation(command_id, throttle_ok=True)
        if found is THROTTLED:
            throttled += 1
            if throttled > THROTTLE_LIMIT:
                raise InstallExit(EXIT_TRANSPORT, "AWS keeps throttling the run's state requests; the run continues "
                                  "on the desktop", hint=_watch_again(desk.target), kind="throttled",
                                  data=_handle(desk, key, command_id, run_id, outcome))
            _sleep(min(60, POLL_SLOW * throttled))
            continue
        throttled = 0
        if not desk.reads:  # the history became unreadable: continue through the log group
            return watch_logs(desk, command_id, key, run_id, max(60, limit_s - int(_now() - started)))
        elapsed = _now() - started
        if found is None:
            if elapsed > APPEAR_WAIT:
                raise InstallExit(EXIT_EDH_ERROR, f"SSM does not show command {command_id} on {desk.target.name}",
                                  hint=_watch_again(desk.target), kind="aws-error",
                                  data=_handle(desk, key, command_id, run_id, None))
        else:
            outcome = found
            outcome.key, outcome.run_id = key, run_id
            for step in outcome.steps:
                if seen.get(step["name"]) != step["status"] and step["status"] not in ("Pending", ""):
                    seen[step["name"]] = step["status"]
                    _step_line(run, step, plugin_label(step))
                    _event(run, "step", run_id=run_id, command_id=command_id, step=step["name"], status=step["status"],
                           status_details=step["status_details"], rc=step["rc"], started_at=step["started_at"],
                           ended_at=step["ended_at"])
                if step["status"] == "InProgress":
                    lines, tokens[step["name"]] = desk.log_tail(command_id, step["name"], limit=1000,
                                                                token=tokens.get(step["name"]))
                    _progress(run, lines, progress)
            if outcome.final:
                return outcome
        if elapsed >= limit_s:
            raise InstallExit(EXIT_TIMEOUT, f"watch limit reached after {duration_text(int(elapsed))}; the run "
                              "continues on the desktop", hint=_watch_again(desk.target), kind="watch-limit",
                              data=_handle(desk, key, command_id, run_id, outcome))
        _sleep(POLL_FAST if elapsed < FAST_PHASE else POLL_SLOW)


def watch_logs(desk, command_id, key, run_id, limit_s) -> Outcome:
    """Follow a command through the PAI log group only (no Run Command reads): its result comes from the finish
    step's summary line."""
    run = desk.run
    run.warn(f"following run {run_id} through the PAI log group: {CAVEAT_LOGS}")
    document = desk.documents.get(key)
    finish = document.finish if document else None
    started = _now()
    tokens, progress, seen = {}, {}, set()
    while True:
        for step in desk.log_steps(command_id):
            if step not in seen:
                seen.add(step)
                run.note(f"{_clock(None)}  {step_label(step):<11} started")
                _event(run, "step", run_id=run_id, command_id=command_id, step=step, status="InProgress")
            lines, tokens[step] = desk.log_tail(command_id, step, limit=1000, token=tokens.get(step))
            _progress(run, lines, progress)
            if step == finish or (finish is None and step.endswith("finish")):
                summary = parse_summary("\n".join(lines))
                if summary is not None:
                    result = str(summary.get("result") or "")
                    status = {"ok": "Success", "cancelled": "Cancelled"}.get(result, "Failed")
                    outcome = Outcome(command_id, key, run_id, status=status, details="from the log group",
                                      started=True, raw={"summary": summary})
                    return outcome
        elapsed = _now() - started
        if elapsed >= limit_s:
            raise InstallExit(EXIT_TIMEOUT, f"watch limit reached after {duration_text(int(elapsed))}; the run "
                              "continues on the desktop", hint=_watch_again(desk.target), kind="watch-limit",
                              data=_handle(desk, key, command_id, run_id, None))
        _sleep(POLL_SLOW)


def _step_line(run, step, label):
    when = step.get("_start") if step["status"] == "InProgress" else None
    text = f"{_clock(when)}  {step_label(step['name']):<11} {label:<9}"
    if step.get("seconds") is not None:
        text += f" {duration_text(step['seconds'])}"
    run.note(text.rstrip())


def _progress(run, lines, seen):
    """Render the newest ``PAI-PROGRESS <stage> <done>/<total> <unit> <text>`` line of each stage in a batch, at most
    once every PROGRESS_EVERY seconds per stage unless its text changed."""
    newest = {}
    for line in lines:
        match = PROGRESS_RE.search(line)
        if match:
            newest[match.group("stage")] = match
    for stage, match in newest.items():
        text = (match.group("text") or "").strip()
        shown = f"{text} {match.group('done')} of {match.group('total')} {match.group('unit')}".strip()
        last = seen.get(stage)
        if last and last[0] == text and _now() - last[1] < PROGRESS_EVERY:
            continue
        seen[stage] = (text, _now())
        run.note(f"{_clock(None)}  {stage:<11} running   {shown}")
        _event(run, "progress", stage=stage, done=match.group("done"), total=match.group("total"),
               unit=match.group("unit"), text=text)


def _watch_again(target) -> str:
    return (f"Watch again: pai edh desktop install {target.name} --status --follow. "
            f"Stop it: pai edh desktop install {target.name} --cancel.")


def _handle(desk, key, command_id, run_id, outcome) -> dict:
    data = {"desktop": desk.target.ref(), "instance_id": desk.iid, "cluster_id": desk.sw.cluster_id,
            "document": {"key": key, "name": desk.sw.name(key), "version": DOCUMENT_VERSION},
            "run_id": run_id, "command_id": command_id, "log_group": desk.sw.log_group}
    if outcome is not None:
        data["steps"] = outcome.view()
        data["log_streams"] = [desk.stream(command_id, s["name"]) for s in outcome.steps if s.get("started_at")]
    return data


# ---------------------------------------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------------------------------------

def _failing_step(outcome, document) -> dict | None:
    finish = document.finish if document else None
    for step in outcome.steps:
        if step["status"] in ("Failed", "TimedOut") and step["name"] != finish:
            return step
    for step in outcome.steps:
        if step["status"] in ("Failed", "TimedOut"):
            return step
    return None


def _hint_for(step_name, rc, reason, target, kind) -> str:
    text = (reason or "").lower()
    name = target.name
    if kind == "cancelled":
        return f"The run was cancelled; run `pai edh desktop install {name}` to resume."
    if rc == 75 and ("settings" in text or "release floor" in text):
        return OP_REFUSALS[75][2]
    if rc == 75:
        return ("EDH's own setup of the desktop did not finish in time (it restarts the desktop up to four times); "
                f"try again later: pai edh desktop install {name}")
    if rc == 73:
        return f"Another PAI job runs on {name}: pai edh desktop install {name} --status --follow, or --cancel."
    if rc == 69:
        return (f"A prerequisite is missing or failed; run `pai edh desktop install {name}` first, then the add-on."
                if step_name and "check" in step_name else f"An earlier stage failed; see its reason. {RERUN}")
    if rc in (64, 65):
        return ("The desktop refused the document: it is not an Ubuntu 24.04 x86_64 desktop of this cluster, its SSM "
                "Agent is too old, or this document version is retired (the PAI administrator's update may still "
                "be in progress).")
    if "driver" in text or "nvidia-smi" in text:
        return ("EDH's GPU driver for this cluster is missing or older than PAI needs. The cluster's GRID setting "
                "must be raised by an EDH administrator; it reaches new desktops.")
    if "kernel" in text:
        return ("A newer kernel is installed than the one running, and EDH's GPU driver would not survive a "
                "reboot. Do not reboot. Re-create the desktop: your home directory on the shared file system "
                "survives.")
    if "disk" in text or "free space" in text or "no space" in text:
        return f"The desktop's disk is too small: re-create it with --disk {DEFAULT_INSTALL_DISK_GB} or larger."
    if any(w in text for w in ("digest", "checksum", "sha-256", "sha256", "signature")):
        return ("Refusing to install: the download does not match the pinned digest. Report it to the PAI "
                "maintainers; never bypass the check.")
    if any(w in text for w in ("download", "dns", "proxy", "reach", "connect", "egress", "tls")):
        return ("The desktop could not reach a download host. Check the NAT route, DNS filtering, the egress "
                f"allow-list and the proxy. {RERUN}")
    if step_name and step_name.endswith("verify"):
        return f"The verify step lists the failing checks above. {RERUN}"
    return RERUN


def evaluate(desk, outcome, document) -> tuple:
    """(data, lines) for a successful run; raises InstallExit with the mapped exit code otherwise."""
    target = desk.target
    data = _handle(desk, outcome.key, outcome.command_id, outcome.run_id, outcome)
    summary = None
    if outcome.status == "Success" or outcome.started:
        finish = document.finish if document else None
        if outcome.raw.get("summary"):
            summary = outcome.raw["summary"]
        elif finish:
            summary = parse_summary(desk.output(outcome.command_id, finish))
    if summary:
        data["summary"] = summary
    details = outcome.details
    if outcome.status == "Success" and (summary is None or summary.get("result") in (None, "", *SUCCESS_RESULTS)):
        data.update(result="ok", failed_step=None, reason=None)
        return data, []
    if details == "AccessDenied":
        raise InstallExit(EXIT_AUTH, f"your AWS identity may not run PAI documents on {target.name}",
                          hint=aws_exit(AwsError("AccessDenied", "", "SendCommand"), "").hint, kind="access-denied",
                          data={**data, "result": "failed"})
    if details in ("DeliveryTimedOut", "Undeliverable") and not outcome.started:
        raise InstallExit(EXIT_CONFLICT, f"the desktop's SSM Agent did not pick up the {outcome.key} command "
                          "(it was not delivered in time)",
                          hint="Wait or start the desktop, then retry. If it persists, check the desktop's egress to "
                               "the SSM endpoints (NAT or VPC endpoints).", kind="not-delivered",
                          data={**data, "result": "failed"})
    if outcome.status == "Cancelled" or (summary or {}).get("result") == "cancelled":
        data.update(result="cancelled")
        raise InstallExit(EXIT_ABORTED, f"the {outcome.key} run {outcome.run_id} was cancelled",
                          hint=_hint_for(None, 143, None, target, "cancelled"), kind="cancelled", data=data)
    step = _failing_step(outcome, document)
    rc = step["rc"] if step else None
    if step is None and summary and summary.get("failed_step"):
        step = {"name": summary["failed_step"], "status": "Failed", "rc": None}
    name = step["name"] if step else None
    text = desk.output(outcome.command_id, name) if (step and outcome.started) else ""
    reason = fatal_reason(text) or (summary or {}).get("reason") or (step or {}).get("status_details") or details
    tail = _last_lines(text)
    data.update(result="failed", failed_step=name, reason=sanitize(reason, 500) if reason else None, tail=tail)
    if step and step["status"] == "TimedOut":
        code, kind = EXIT_TIMEOUT, "step-timeout"
    elif rc == 75 and reason and ("settings" in reason or "release floor" in reason):
        code, kind = OP_REFUSALS[75][:2]   # s00-prepare could not read the release floor, not EDH's setup
    elif rc in STEP_EXIT:
        code, kind = STEP_EXIT[rc]
    else:
        code, kind = EXIT_EDH_ERROR, "install-failed"
    if code == EXIT_EDH_ERROR and name and step_label(name) == "verify":
        code, kind = EXIT_CHECKS_FAILED, "verify-failed"
    if kind == "cancelled":
        data["result"] = "cancelled"
    for line in tail:
        desk.run.note(f"    {line}")
    where = f"stage {step_label(name)}" if name else f"the {outcome.key} run"
    message = f"{where} failed" + (f": {reason}" if reason else "")
    hint = _hint_for(name, rc, reason, target, kind)
    if name:
        hint += f" Logs: CloudWatch log group {desk.sw.log_group}, stream {desk.stream(outcome.command_id, name)}."
    raise InstallExit(code, message, hint=hint, kind=kind, data=data, stage=name)


def attach_by_status(desk, outcome, limit_s) -> tuple:
    """After DeliveryTimedOut on a run that had started, the run's real end is the desktop's own record:
    follow it through the status document (once a minute)."""
    run = desk.run
    run.warn("SSM gave up waiting for this run although it had started; following it through the desktop's own "
             "status instead")
    started = _now()
    while True:
        status = desk.status(allow_busy=True, fresh=True)
        job = _dict((status or {}).get("job"))
        last = _dict((status or {}).get("last"))
        if last.get("run") == outcome.run_id and last.get("result"):
            result = str(last["result"])
            data = _handle(desk, outcome.key, outcome.command_id, outcome.run_id, outcome)
            data.update(result="ok" if result in SUCCESS_RESULTS else result,
                        failed_step=last.get("failed_step") or None, reason=last.get("reason") or None,
                        source="desktop status")
            if result in SUCCESS_RESULTS:
                return data, []
            if result == "cancelled":
                raise InstallExit(EXIT_ABORTED, f"run {outcome.run_id} was cancelled", kind="cancelled", data=data)
            raise InstallExit(EXIT_EDH_ERROR, f"run {outcome.run_id} failed"
                              + (f" in {step_label(last.get('failed_step'))}" if last.get("failed_step") else "")
                              + (f": {last.get('reason')}" if last.get("reason") else ""),
                              hint=RERUN, kind="install-failed", data=data)
        queued = any(_dict(q).get("run") == outcome.run_id for q in (status or {}).get("queue") or [])
        if (status is not None and job.get("run") != outcome.run_id and not queued
                and _now() - started > 2 * STATUS_MIN_INTERVAL):
            raise InstallExit(EXIT_EDH_ERROR, f"the desktop has no record of the end of run {outcome.run_id}",
                              hint=RERUN, kind="unknown-result",
                              data=_handle(desk, outcome.key, outcome.command_id, outcome.run_id, outcome))
        if _now() - started >= limit_s:
            raise InstallExit(EXIT_TIMEOUT, "watch limit reached; the run continues on the desktop",
                              hint=_watch_again(desk.target), kind="watch-limit")
        _sleep(STATUS_MIN_INTERVAL)


# ---------------------------------------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------------------------------------

@dataclass
class Options:
    """Validated install options (no AWS or EDH call is needed to check them)."""

    addons: list = field(default_factory=list)   # [(key, [tools])]
    stages: list | None = None
    repair: bool = False
    smoke: bool = False
    accept_eula: bool = False
    start: bool = False
    dry_run: bool = False
    watch: bool = False
    no_wait: bool = False
    timeout: int = 3 * 3600
    yes: bool = False


def parse_addons(text) -> list:
    """``ros2,docker,tools:kubectl,nvtop`` -> [("ros2", []), ("docker", []), ("tools", ["kubectl", "nvtop"])].

    ``key:a+b`` gives an add-on a selection; a later token that is no documented add-on name continues it."""
    out, selecting = [], False
    for token in [t.strip() for t in str(text or "").split(",") if t.strip()]:
        key, sep, rest = token.partition(":")
        if sep:
            if not ADDON_RE.fullmatch(key):
                raise Exit(EXIT_USAGE, f"--addons: {key!r} is not an add-on name")
            selection = [r.strip() for r in rest.split("+") if r.strip()]
            for item in selection:
                if not TOOL_RE.fullmatch(item):
                    raise Exit(EXIT_USAGE, f"--addons: {item!r} is not a tool name")
            out.append((key, selection))
            selecting = bool(selection)
        elif selecting and token not in DOCUMENTED_ADDONS and TOOL_RE.fullmatch(token):
            out[-1][1].append(token)
        elif ADDON_RE.fullmatch(token):
            out.append((token, []))
            selecting = False
        else:
            raise Exit(EXIT_USAGE, f"--addons: {token!r} is not an add-on name")
    if not out:
        raise Exit(EXIT_USAGE, "--addons needs at least one add-on")
    seen = set()
    for key, _ in out:
        if key in seen:
            raise Exit(EXIT_USAGE, f"--addons names {key!r} twice")
        seen.add(key)
    return out


# The add-ons that edh-on-aws/desktop renders. A deployment may list more (the settings parameter decides); a
# selection (``key:a+b``) goes to an add-on document with a Tools parameter, which only a ``tools`` add-on has.
DOCUMENTED_ADDONS = ("ros2", "docker", "isaaclab-image")


def parse_stages(text) -> list | None:
    if text is None:
        return None
    stages = [t.strip() for t in str(text).split(",") if t.strip()]
    if not stages:
        raise Exit(EXIT_USAGE, "--stages needs at least one stage")
    for stage in stages:
        if not STAGE_RE.fullmatch(stage):
            raise Exit(EXIT_USAGE, f"--stages: {stage!r} is not a stage name")
    return list(dict.fromkeys(stages))


def check_choices(sw, setup, options) -> None:
    """Add-ons, tools and stages against what is deployed."""
    known_stages = list(setup.revisions) or list(sw.stages or STAGES)
    for stage in options.stages or []:
        if stage not in known_stages:
            raise Exit(EXIT_USAGE, f"--stages: unknown stage {stage!r}", hint="Stages: " + ", ".join(known_stages))
    for key, tools in options.addons:
        if key not in sw.addons:
            raise Exit(EXIT_USAGE, f"--addons: {key!r} is not deployed",
                       hint=("Add-ons: " + ", ".join(sw.addons)) if sw.addons else "No add-ons are deployed.")
        if tools and key != "tools":
            raise Exit(EXIT_USAGE, f"--addons: only the tools add-on takes a selection, not {key!r}")
        for tool in tools:
            if not TOOL_RE.fullmatch(tool) or (sw.tools and tool not in sw.tools):
                raise Exit(EXIT_USAGE, f"--addons: unknown tool {tool!r}",
                           hint=("Tools: " + ", ".join(sw.tools)) if sw.tools else None)
        if len(tools) > 10:
            raise Exit(EXIT_USAGE, "--addons: at most 10 tools at a time")


def setup_parameters(run, setup, options, run_id) -> dict:
    wanted = {"RunId": run_id, "Stages": ",".join(options.stages) if options.stages else "all",
              "Mode": "repair" if options.repair else "install", "Smoke": "yes" if options.smoke else "no",
              "AcceptEula": "yes" if options.accept_eula else "no"}
    explicit = {}
    if options.stages:
        explicit["Stages"] = "--stages"
    if options.repair:
        explicit["Mode"] = "--repair"
    if options.smoke:
        explicit.update(Smoke="--smoke", AcceptEula="--accept-eula")
    return build_parameters(run, setup, wanted, explicit)


def addon_parameters(run, document, key, tools, mode, run_id) -> dict:
    wanted = {"RunId": run_id, "Mode": mode}
    explicit = {"Mode": "--remove-addon"} if mode == "remove" else ({"Mode": "--repair"} if mode == "repair" else {})
    if key == "tools":
        wanted["Tools"] = ",".join(tools) if tools else "default"
        if tools:
            explicit["Tools"] = "--addons tools:..."
    return build_parameters(run, document, wanted, explicit)


class Installer:
    """install, and the modes --status, --cancel, --logs and --remove-addon, on one resolved desktop."""

    def __init__(self, run, target, aws, sw):
        self.run, self.target, self.aws, self.sw = run, target, aws, sw
        self.desk = Desk(run, target, aws, sw)

    @property
    def setup(self) -> Document:
        return self.desk.document("setup")

    def header(self) -> str:
        t = self.target
        state = t.raw.get("session_state") or "?"
        return (f"Desktop {t.name} ({t.raw.get('instance_type') or '?'}, {state}) - instance {t.instance_id} - "
                f"cluster {self.sw.cluster_id}")

    # -- install ---------------------------------------------------------------------------------------------

    def install(self, options, just_started=False, after_create=False) -> tuple:
        run, desk = self.run, self.desk
        try:
            prepared = self._prepare_install(options, just_started, after_create)
        except KeyboardInterrupt:
            raise InstallExit(EXIT_ABORTED, f"interrupted before the setup was sent: nothing runs on "
                              f"{self.target.name}", kind="interrupted", data={"desktop": self.target.ref()})
        if prepared[0] == "done":
            return prepared[1], prepared[2]
        _, rows, run_id, params, revision = prepared
        command_id = desk.send("setup", params, run_id, revision)
        run.note(f"Sending setup as run {run_id} (command {command_id}).")
        _event(run, "sent", run_id=run_id, command_id=command_id, document=self.sw.name("setup"))
        if not options.watch:
            data = _handle(desk, "setup", command_id, run_id, None)
            data.update(result="running", plan=rows, setup_revision=revision)
            lines = [f"Sent setup to {self.target.name} as run {run_id} (command {command_id}).",
                     f"Watch: pai edh desktop install {self.target.name} --status --follow"]
            if options.addons:
                names = ",".join(k + (":" + "+".join(t) if t else "") for k, t in options.addons)
                run.warn("--no-wait sends the setup only; send the add-ons once it finished: "
                         f"pai edh desktop install {self.target.name} --addons {names}")
                data["addons_not_sent"] = [k for k, _ in options.addons]
            return data, lines
        data, lines = self._follow(command_id, "setup", run_id, options, plan_rows=rows, revision=revision)
        return data, lines

    def _prepare_install(self, options, just_started, after_create) -> tuple:
        """Everything before the setup is sent: ("done", data, lines) when nothing is to be sent, else
        ("send", plan rows, run id, parameters, setup revision)."""
        run, desk = self.run, self.desk
        check_skew(run, self.sw, self.setup)
        check_choices(self.sw, self.setup, options)
        run.note(self.header())
        running = desk.in_flight()
        setup_running = [c for c in running or [] if c["key"] == "setup"]
        # Confirm it with the desktop's own record, unless a status request would be a third PAI command.
        if (setup_running and len(running) < MAX_IN_FLIGHT
                and desk.on_desktop(setup_running[0], desk.status(allow_busy=True)) is False):
            gone = setup_running.pop(0)
            desk.gone.add(gone["command_id"])
            running = [c for c in running if c is not gone]
            run.warn(f"SSM still shows setup run {gone['run_id']} as running, but the desktop does not run it (the "
                     "desktop was stopped or restarted during it); starting a new run, which resumes it")
        if setup_running:
            current = setup_running[0]
            run.note(f"Another PAI setup is running on {self.target.name} (run {current['run_id']}, command "
                     f"{current['command_id']}): watching it instead.")
            if options.dry_run:
                data = _handle(desk, "setup", current["command_id"], current["run_id"], None)
                data.update(result="attached", plan=[], dry_run=True)
                return "done", data, [f"A real run would watch run {current['run_id']} instead."]
            if not options.watch:
                data = _handle(desk, "setup", current["command_id"], current["run_id"], None)
                data["result"] = "running"
                return "done", data, [f"Run {current['run_id']} is running on {self.target.name}.",
                                      f"Watch: pai edh desktop install {self.target.name} --status --follow"]
            data, lines = self._follow(current["command_id"], "setup", current["run_id"], options, attached=True)
            data["attached"] = True
            return "done", data, lines
        desk.check_capacity("status", running)
        if not options.dry_run and not after_create:
            ensure_agent(run, self.target, just_started)
        status = self.prewait(dry_run=options.dry_run, patient=after_create or just_started)
        if status is not None:
            for line in status_lines(self.target, status):
                run.note(line)
        rows = plan(self.sw, self.setup, status, options.stages, options.repair)
        revision = self.setup.doc_rev or self.sw.setup_revision
        run.note(f"Plan (setup revision {revision or 'unknown'}):")
        for line in plan_lines(rows):
            run.note(line)
        if rows and all(r["action"] != "run" for r in rows):
            run.note("Every stage is up to date; the run re-checks the desktop (a few minutes).")
        self._warnings(status)
        _event(run, "plan", plan=rows, setup_revision=revision)
        run_id = new_run_id()
        params = setup_parameters(run, self.setup, options, run_id)
        if options.dry_run:
            data, lines = self._dry_run(options, rows, status, run_id, params, revision)
            return "done", data, lines
        desk.check_capacity("setup")
        return "send", rows, run_id, params, revision

    def prewait(self, dry_run=False, patient=False) -> dict | None:
        """Wait (up to 45 minutes) until EDH's own setup of the desktop has finished, so that the long setup
        command stays out of EDH's reboot window. The status is read at most once a minute. A desktop that was
        not just started or created and does not answer three times in a row stops the command (exit 8)."""
        run, desk = self.run, self.desk
        started = _now()
        last, silent = None, 0
        while True:
            try:
                status = desk.status()
            except InstallExit as exc:
                if not (patient and exc.kind == "agent-offline"):
                    raise
                status = None
            boot = edh_state(status)
            if status is not None and boot != "waiting":
                if boot not in ("done", ""):
                    run.warn(f"the desktop reports EDH's setup as {boot!r}; the preflight step checks it again")
                return status
            if dry_run:
                if status is None:
                    raise InstallExit(EXIT_CONFLICT, f"{self.target.name} did not answer the status request",
                                      hint="Wait a minute and retry.", kind="no-answer")
                run.note("EDH is still setting up the desktop; a real run waits for it first.")
                return status
            silent = silent + 1 if status is None else 0
            if silent >= 3 and not patient:
                raise InstallExit(EXIT_CONFLICT, f"{self.target.name} does not answer PAI's status requests",
                                  hint="Its SSM Agent may be stuck or cut off: check the desktop's egress to the SSM "
                                       "endpoints (NAT or VPC endpoints), or stop and start the desktop.",
                                  kind="no-answer", data={"desktop": self.target.ref()})
            reason = _dict((status or {}).get("edh")).get("reason") or (
                "the desktop does not answer (EDH may be restarting it)" if status is None else "in progress")
            if reason != last:
                run.note(f"EDH is still setting up {self.target.name}: {reason}. Waiting (up to 45 minutes).")
                last = reason
            if _now() - started >= BOOTSTRAP_WAIT:
                raise InstallExit(EXIT_TIMEOUT, f"EDH's own setup of {self.target.name} has not finished after "
                                  "45 minutes", hint=_hint_for(None, 75, None, self.target, None),
                                  kind="edh-setup-pending", data={"desktop": self.target.ref(), "reason": reason})
            _sleep(BOOTSTRAP_POLL)

    def _warnings(self, status):
        _schedule_warning(self.run, self.target)
        disk = _dict((status or {}).get("disk"))
        stages = _dict((status or {}).get("stages"))
        first = not any(_dict(v).get("installed") for v in stages.values())
        free = disk.get("root_free_gb")
        floor = disk.get("min_free_gb_first") if isinstance(disk.get("min_free_gb_first"), (int, float)) else \
            FIRST_INSTALL_MIN_FREE_GB
        if first and isinstance(free, (int, float)) and not isinstance(free, bool) and free < floor:
            self.run.warn(f"{self.target.name} has {free} GB free; a first install needs about {floor} GB. Re-create "
                          f"it with --disk {DEFAULT_INSTALL_DISK_GB} or larger if the preflight refuses.")

    def _dry_run(self, options, rows, status, run_id, params, revision) -> tuple:
        desk = self.desk
        requests = [desk.request("setup", params, run_id, revision)]
        for key, tools in options.addons:
            document = desk.document(f"addon-{key}")
            check_skew(self.run, self.sw, document)
            addon_id = new_run_id()
            requests.append(desk.request(f"addon-{key}", addon_parameters(self.run, document, key, tools,
                                                                          "repair" if options.repair else "install",
                                                                          addon_id), addon_id))
        data = _handle(desk, "setup", None, run_id, None)
        data.update(result="planned", dry_run=True, plan=rows, setup_revision=revision, requests=requests)
        lines = [f"Dry run: only the read-only status document was sent to {self.target.name}.",
                 "A real run sends:"]
        for request in requests:
            lines.append(json.dumps(request, indent=2, sort_keys=True))
        return data, lines

    def _watch(self, command_id, key, run_id, timeout) -> Outcome:
        """watch(), with Ctrl-C turned into a detach: the run continues on the desktop, nothing is cancelled."""
        try:
            return watch(self.desk, command_id, key, run_id, timeout)
        except KeyboardInterrupt:
            what = "installation" if key == "setup" else ("add-on" if key.startswith("addon-") else key)
            raise InstallExit(EXIT_ABORTED, f"Detached. The {what} continues on the desktop.",
                              hint=_watch_again(self.target), kind="detached",
                              data={**_handle(self.desk, key, command_id, run_id, None), "result": "detached"})

    def _follow(self, command_id, key, run_id, options, plan_rows=None, revision=None, attached=False) -> tuple:
        run, desk = self.run, self.desk
        document = desk.document(key)
        began = _now()
        outcome = self._watch(command_id, key, run_id, options.timeout)
        if (outcome.details == "DeliveryTimedOut" and outcome.started) and outcome.status != "Success":
            data, _ = attach_by_status(desk, outcome, max(60, options.timeout - int(_now() - began)))
        else:
            try:
                data, _ = evaluate(desk, outcome, document)
            except InstallExit as exc:
                if key == "setup" and not attached and self._interrupted(outcome, exc):
                    run.warn(f"run {run_id} was interrupted (the desktop or its agent restarted); sending it again "
                             "once")
                    new_id = new_run_id()
                    params = setup_parameters(run, self.setup, options, new_id)
                    desk.check_capacity("setup")
                    command_id = desk.send("setup", params, new_id, revision)
                    run.note(f"Sending setup as run {new_id} (command {command_id}).")
                    outcome = self._watch(command_id, key, new_id, options.timeout)
                    data, _ = evaluate(desk, outcome, document)
                    run_id = new_id
                else:
                    raise
        if plan_rows is not None:
            data["plan"] = plan_rows
        if revision:
            data["setup_revision"] = revision
        summary = data.get("summary") or {}
        lines = []
        if summary.get("stages"):
            lines += [f"  {stage:<11} {result}" for stage, result in summary["stages"].items()]
        if key == "setup" and options.addons:
            addon_results, failure = self._addons(options)
            data["addons"] = addon_results
            lines += [f"  add-on {a['key']:<14} {a['result']}" for a in addon_results]
            if failure is not None:
                failure.data = {**data, **(failure.data or {}), "addons": addon_results}
                raise failure
        took = duration_text(int(_now() - began))
        if key == "setup":
            lines.append(f"Done in {took}. Open a new terminal, or sign out and in, to get the new commands: "
                         "isaacsim, isaaclab, pai.")
            lines.append("Running the same command again later updates only what changed.")
        else:
            lines.append(f"{key} done in {took}.")
        data["next_steps"] = [f"pai edh desktop install {self.target.name} --status"]
        return data, lines

    def _interrupted(self, outcome, exc) -> bool:
        """A run that ended without a PAI exit code may have been cut by a restart of the desktop or its agent:
        the desktop's status then reports it as interrupted."""
        step = _failing_step(outcome, self.desk.documents.get(outcome.key))
        if step is None or step.get("rc") in STEP_EXIT or step.get("rc") == 0 or exc.kind in ("cancelled",
                                                                                              "access-denied"):
            return False
        try:
            status = self.desk.status(allow_busy=True, fresh=True)
        except InstallExit:
            return False
        last = _dict((status or {}).get("last"))
        job = _dict((status or {}).get("job"))
        return ((last.get("run") == outcome.run_id and last.get("result") == "interrupted")
                or (job.get("run") == outcome.run_id and (job.get("stale") is True
                                                          or job.get("state") == "interrupted")))

    def _addons(self, options) -> tuple:
        """Each add-on after the setup succeeded, one at a time; returns (results, first failure or None)."""
        results, failure = [], None
        mode = "repair" if options.repair else "install"
        for key, tools in options.addons:
            doc_key = f"addon-{key}"
            document = self.desk.document(doc_key)
            check_skew(self.run, self.sw, document)
            run_id = new_run_id()
            params = addon_parameters(self.run, document, key, tools, mode, run_id)
            try:
                self.desk.check_capacity(doc_key)
                command_id = self.desk.send(doc_key, params, run_id)
                self.run.note(f"Sending add-on {key} as run {run_id} (command {command_id}).")
                _event(self.run, "sent", run_id=run_id, command_id=command_id, document=document.name)
                outcome = self._watch(command_id, doc_key, run_id, options.timeout)
                evaluate(self.desk, outcome, document)
                results.append({"key": key, "run_id": run_id, "command_id": command_id, "result": "ok"})
            except InstallExit as exc:
                results.append({"key": key, "run_id": run_id, "result": "failed", "reason": exc.message})
                if exc.kind == "detached":
                    raise
                failure = failure or exc
        return results, failure

    # -- remove-addon --------------------------------------------------------------------------------------

    def remove_addon(self, key, options) -> tuple:
        if key not in self.sw.addons:
            raise Exit(EXIT_USAGE, f"--remove-addon: {key!r} is not deployed",
                       hint=("Add-ons: " + ", ".join(self.sw.addons)) if self.sw.addons else None)
        doc_key = f"addon-{key}"
        document = self.desk.document(doc_key)
        check_skew(self.run, self.sw, document)
        run_id = new_run_id()
        params = addon_parameters(self.run, document, key, [], "remove", run_id)
        if options.dry_run:
            data = _handle(self.desk, doc_key, None, run_id, None)
            data.update(result="planned", dry_run=True, requests=[self.desk.request(doc_key, params, run_id)])
            return data, [json.dumps(data["requests"][0], indent=2, sort_keys=True)]
        self.run.confirm(f"Remove the add-on {key} from {self.target.name}?", options.yes)
        ensure_agent(self.run, self.target, False)
        self.desk.check_capacity(doc_key)
        command_id = self.desk.send(doc_key, params, run_id)
        self.run.note(f"Sending the removal of {key} as run {run_id} (command {command_id}).")
        if not options.watch:
            data = _handle(self.desk, doc_key, command_id, run_id, None)
            data["result"] = "running"
            return data, [f"Sent the removal of {key} as run {run_id} (command {command_id})."]
        outcome = self._watch(command_id, doc_key, run_id, options.timeout)
        data, _ = evaluate(self.desk, outcome, document)
        return data, [f"Removed the add-on {key} from {self.target.name}."]

    # -- status ----------------------------------------------------------------------------------------------

    def show_status(self, follow, timeout) -> tuple:
        run, desk = self.run, self.desk
        run.note(self.header())
        running = desk.in_flight()
        last_setup = desk.commands(executing=False, document="setup", limit_pages=1)
        status, note = None, None
        if running is not None and len(running) >= MAX_IN_FLIGHT:
            note = "the desktop runs two PAI jobs; no status request was sent (it would take an agent worker)"
        else:
            status = desk.status(allow_busy=True)
            if status is None:
                note = "the desktop did not answer the status request"
        data = {"desktop": self.target.ref(), "instance_id": desk.iid, "cluster_id": self.sw.cluster_id,
                "source": "status document" if status else "run command history",
                "in_flight": running, "log_group": self.sw.log_group}
        lines = []
        if status is not None:
            data.update(status_view(status, self.setup))
            lines += status_lines(self.target, status)
            lines += status_table(data)
        if last_setup:
            last = last_setup[0]
            data["last_setup_command"] = last
            lines.append(f"Last setup command: run {last['run_id']} ({last['status']}, {_iso(last['requested'])}).")
        if note:
            run.warn(note)
        for command in running or []:
            lines.append(f"Running now: {command['key']} run {command['run_id']} ({command['status']}).")
        if data.get("update_available"):
            lines.append(f"Update available: pai edh desktop install {self.target.name}")
        if not follow:
            return data, lines
        for line in lines:
            _show(run, line)
        _event(run, "status", **{k: v for k, v in data.items() if k != "in_flight"})
        current = next((c for c in running or [] if c["key"] not in OP_KEYS), None)
        if current is None:
            return data, ["No PAI job is running."]
        options = Options(watch=True, timeout=timeout)
        follow_data, follow_lines = self._follow(current["command_id"], current["key"], current["run_id"], options,
                                                 attached=True)
        data["followed"] = follow_data
        return data, follow_lines

    # -- cancel ----------------------------------------------------------------------------------------------

    def cancel(self, run_id, yes) -> tuple:
        run, desk = self.run, self.desk
        if "cancel" not in self.sw.documents:
            raise InstallExit(EXIT_NOT_FOUND, "the PAI cancel document is not deployed", hint=NOT_DEPLOYED,
                              kind="not-deployed")
        running = desk.in_flight()
        jobs = [c for c in running or [] if c["key"] not in OP_KEYS]
        if run_id:
            jobs = [c for c in jobs if c["run_id"] == run_id] if running is not None else []
        if running is not None and not jobs:
            what = f"run {run_id}" if run_id else "PAI job"
            return ({"desktop": self.target.ref(), "cancelled": False, "state": "none"},
                    [f"No {what} is running on {self.target.name}."])
        label = f"run {run_id}" if run_id else "the current PAI job"
        run.confirm(f"Cancel {label} on {self.target.name}? Finished stages stay installed; the next install "
                    "resumes.", yes)
        outcome, text = desk.op("cancel", {"RunId": run_id or "current"})
        answer = next((v for v in _json_lines(text) if "cancelled" in v), None)
        answer = sanitize_obj(answer) if answer else {}
        data = {"desktop": self.target.ref(), "run_id": run_id or answer.get("run") or "current",
                "cancelled": bool(answer.get("cancelled")), "state": answer.get("state"),
                "detail": answer.get("detail")}
        if outcome is not None and outcome.status != "Success":
            if outcome.details == "AccessDenied":
                raise InstallExit(EXIT_AUTH, f"your AWS identity may not run PAI documents on {self.target.name}",
                                  hint=aws_exit(AwsError("AccessDenied", "", ""), "").hint, kind="access-denied")
            refused = op_exit("cancel", self.target, outcome, text)
            if refused is not None:
                refused.data = {**data, **(refused.data or {})}
                raise refused
            raise InstallExit(EXIT_EDH_ERROR, "the cancel document did not finish on the desktop", kind="cancel-failed",
                              hint=f"Check the run: pai edh desktop install {self.target.name} --status", data=data)
        lines = [f"Cancel sent: {data['detail'] or data['state'] or 'requested'}."]
        # Only the run that was cancelled (the named one, else the one the desktop stopped) is waited for; with
        # nothing running there, the commands the desktop has not picked up yet. Other jobs are left alone.
        named = run_id or (answer.get("run") if answer.get("cancelled") else None)
        stopping = [c for c in jobs if c["run_id"] == named] if named else [c for c in jobs if c["status"] == "Pending"]
        for command in jobs:
            if command not in stopping:
                when = "runs after it" if command["status"] == "Pending" else "is next and starts now"
                lines.append(f"{command['key']} run {command['run_id']} {when}; stop it with "
                             f"pai edh desktop install {self.target.name} --cancel --run {command['run_id']}.")
        waiting = []
        for command in stopping:
            if command["status"] != "Pending":
                waiting.append(command)
            elif self.sw.cancel_command:
                try:
                    self.aws.call("ssm", "cancel_command", CommandId=command["command_id"], InstanceIds=[desk.iid])
                    lines.append(f"Dropped command {command['command_id']}, which the desktop had not picked up yet.")
                    waiting.append(command)
                except AwsError as err:
                    run.warn(f"could not drop the undelivered command {command['command_id']} ({err.code})")
            else:
                lines.append(f"Command {command['command_id']} was not delivered yet; it expires after its "
                             f"{self.sw.delivery(command['key']) // 60}-minute delivery window.")
        settled = []
        started = _now()
        for command in waiting:
            while True:
                outcome = desk.invocation(command["command_id"]) if desk.reads else None
                if outcome is None or outcome.final:
                    if outcome is not None:
                        settled.append({"command_id": command["command_id"], "key": command["key"],
                                        "run_id": command["run_id"], "status": outcome.status})
                        lines.append(f"{command['key']} run {command['run_id']}: {outcome.status}.")
                    break
                if _now() - started >= CANCEL_SETTLE:
                    raise InstallExit(EXIT_TIMEOUT, f"{command['key']} run {command['run_id']} has not stopped yet",
                                      hint=f"Check again: pai edh desktop install {self.target.name} --status",
                                      kind="cancel-pending", data=data)
                _sleep(OP_POLL * 2)
        data["commands"] = settled
        return data, lines

    # -- logs ------------------------------------------------------------------------------------------------

    def logs(self, run_id, step, lines_wanted, follow, timeout) -> tuple:
        run, desk = self.run, self.desk
        lines_wanted = lines_wanted or 200
        command = None
        history = desk.commands(executing=False, limit_pages=2)
        if history is not None:
            jobs = [c for c in history if c["key"] not in OP_KEYS]
            if run_id:
                jobs = [c for c in jobs if c["run_id"] == run_id]
            command = jobs[0] if jobs else None
            if command is None and run_id:
                return self._logs_document(run_id, step, lines_wanted)
            if command is None:
                return ({"desktop": self.target.ref(), "runs": []}, [f"No PAI run on {self.target.name} yet."])
        if command is None:
            return self._logs_document(run_id, step, lines_wanted)
        key = command["key"]
        document = desk.document(key)
        outcome = desk.invocation(command["command_id"])
        if step and step != "all":
            name = document.step_name(step)
            if name is None:
                raise Exit(EXIT_USAGE, f"--step: {step!r} is not a step of the {key} document",
                           hint="Steps: " + ", ".join(s.label for s in document.steps))
            steps = [name]
        elif step == "all":
            steps = [s.name for s in document.steps]
        else:
            failing = _failing_step(outcome, document) if outcome else None
            steps = [failing["name"] if failing else (document.finish or document.steps[-1].name)]
        out, data_steps = [], []
        for name in steps:
            text, _ = desk.log_tail(command["command_id"], name, limit=lines_wanted)
            if not text and desk.reads:
                text = _last_lines(desk.output(command["command_id"], name), lines_wanted)
            data_steps.append({"step": name, "lines": text[-lines_wanted:],
                               "stream": desk.stream(command["command_id"], name)})
            out.append(f"== {step_label(name)} ({desk.stream(command['command_id'], name)})")
            out += text[-lines_wanted:] or ["(no output yet)"]
        if not any(s["lines"] for s in data_steps) and not desk.logs_ok:
            return self._logs_document(command["run_id"], steps[0], lines_wanted)
        data = {"desktop": self.target.ref(), "run_id": command["run_id"], "command_id": command["command_id"],
                "document": key, "log_group": self.sw.log_group, "steps": data_steps}
        if follow and outcome is not None and not outcome.final:
            for line in out:
                _show(run, line)
            out = self._follow_logs(command["command_id"], steps[-1], timeout)
        return data, out

    def _follow_logs(self, command_id, step, timeout) -> list:
        desk = self.desk
        started = _now()
        _, token = desk.log_tail(command_id, step, limit=10000)
        while _now() - started < timeout:
            try:
                new, token = desk.log_tail(command_id, step, limit=1000, token=token)
            except KeyboardInterrupt:
                return ["Stopped following; the run continues."]
            for line in new:
                _show(self.run, line)
            outcome = desk.invocation(command_id) if desk.reads else None
            if outcome is not None and outcome.final:
                return [f"The run ended: {outcome.status}."]
            try:
                _sleep(5)
            except KeyboardInterrupt:
                return ["Stopped following; the run continues."]
        return ["Stopped following (time limit); the run continues."]

    def _logs_document(self, run_id, step, lines_wanted) -> tuple:
        """The fallback when the PAI log group is not readable: the logs document prints the local step log."""
        if "logs" not in self.sw.documents:
            raise InstallExit(EXIT_NOT_FOUND, "the step logs are not readable and the PAI logs document is not "
                              "deployed", hint=NOT_DEPLOYED, kind="not-deployed")
        document = self.desk.document("logs")
        wanted = {"RunId": run_id or "last", "Lines": str(lines_wanted)}
        if step and step != "all":
            spec = document.parameters.get("Step")
            choices = spec.allowed_values if spec else None
            name = step if not choices or step in choices else next(
                (c for c in choices if step_label(c) == step), None)
            if name is None:
                raise Exit(EXIT_USAGE, f"--step: {step!r} is not a step the logs document knows",
                           hint="Steps: " + ", ".join(choices or ()))
            wanted["Step"] = name
        self.desk.check_capacity("logs")
        outcome, text = self.desk.op("logs", wanted)
        if outcome is not None and outcome.status != "Success":
            refused = op_exit("logs", self.target, outcome, text)
            if refused is not None:
                raise refused
            raise InstallExit(EXIT_EDH_ERROR, "the logs document did not finish on the desktop", kind="logs-failed")
        header = next(_json_lines(text.split("\n", 1)[0]), {}) if text else {}
        body = text.split("\n", 1)[1] if "\n" in text else ""
        lines = _last_lines(body, lines_wanted)
        data = {"desktop": self.target.ref(), "source": "logs document", "header": sanitize_obj(header),
                "lines": lines}
        return data, lines or ["(no output)"]


def status_view(status, setup) -> dict:
    """The status document's values, projected (and the expected revisions of the deployed setup document)."""
    expected = setup.revisions if setup else {}
    stages = []
    stale = False
    for stage, entry in _dict(status.get("stages")).items():
        entry = _dict(entry)
        want = expected.get(stage) or entry.get("expected")
        installed = entry.get("installed") or None
        if want and installed and want != installed:
            stale = True
        stages.append({"stage": stage, "expected": want, "installed": installed, "state": entry.get("state"),
                       "at": entry.get("at") or None})
    keep = ("edh", "gpu", "kernel", "disk", "addons", "job", "queue", "last", "at")
    view = {k: status.get(k) for k in keep if k in status}
    view["stages"] = stages
    view["update_available"] = stale
    return view


def status_table(view) -> list:
    rows = [(s["stage"], s.get("expected") or "-", s.get("installed") or "-", s.get("state") or "-",
             s.get("at") or "") for s in view.get("stages") or []]
    lines = _desktop.table(("STAGE", "EXPECTED", "INSTALLED", "STATE", "AT"), rows) if rows else []
    addons = _dict(view.get("addons"))
    if addons:
        lines.append("Add-ons: " + ", ".join(f"{k} {_dict(v).get('state') or '?'}" for k, v in addons.items()))
    job = _dict(view.get("job"))
    if job.get("run"):
        lines.append(f"Job: run {job.get('run')} ({job.get('kind') or '?'}) {job.get('state') or ''} in step "
                     f"{job.get('step') or '?'} since {job.get('since') or '?'}, heartbeat {job.get('heartbeat') or '?'}")
    last = _dict(view.get("last"))
    if last.get("run"):
        lines.append(f"Last run: {last.get('run')} {last.get('result') or ''}"
                     + (f" in {last.get('failed_step')}" if last.get("failed_step") else "")
                     + (f": {last.get('reason')}" if last.get("reason") else ""))
    return lines


# ---------------------------------------------------------------------------------------------------------
# On the desktop with no AWS identity of one's own
# ---------------------------------------------------------------------------------------------------------

def local_status(path: Path = None) -> dict | None:
    """The status snapshot the documents keep on the desktop (readable by every local account), or None."""
    path = path or LOCAL_STATUS
    try:
        if not path.is_file() or path.stat().st_size > LOCAL_STATUS_LIMIT:
            return None
        return parse_status(path.read_text(encoding="utf-8", errors="replace").replace("\n", " ").strip() + "\n")
    except OSError:
        return None


def sso_reminder(run, aws) -> None:
    """On a desktop, a cached AWS sign-in sits in the home directory that every desktop of the user mounts."""
    cache = SSO_CACHE.expanduser()
    try:
        cached = aws.method == "sso" or (cache.is_dir() and any(cache.iterdir()))
    except OSError:
        cached = aws.method == "sso"
    if cached:
        run.note("Reminder: your AWS sign-in is cached in your home directory, which all your desktops share. Sign "
                 "out (`aws sso logout`) before you share a desktop in Collaborate mode.")


# ---------------------------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------------------------

def require_cluster(run) -> str:
    """The configured EDH cluster id: the settings parameter is checked against it."""
    cluster = str(getattr(run.settings, "cluster_id", None) or "")
    if not _desktop.CLUSTER_ID_RE.fullmatch(cluster):
        raise Exit(EXIT_USAGE, "the EDH cluster id is not set" if not cluster else f"invalid EDH cluster id {cluster!r}",
                   hint="Run `pai edh login` (it remembers the cluster), pass --cluster-id or set PAI_EDH_CLUSTER.")
    return cluster


def _open(run, target) -> tuple:
    """(Aws, SoftwareSettings) after the desktop was resolved from the caller's own list."""
    require_cluster(run)
    region = (target.here or {}).get("region")
    aws = Aws(run, region=region).open()
    if target.here:
        sso_reminder(run, aws)
    sw = discover(aws, run.settings)
    return aws, sw


def _validate_flags(addons, stages, repair, smoke, accept_eula, start, dry_run, no_wait, watch_flag, status_mode,
                    follow, cancel_mode, run_id, logs_mode, step, lines, remove_addon, timeout) -> dict:
    modes = [m for m, on in (("--status", status_mode), ("--cancel", cancel_mode), ("--logs", logs_mode),
                             ("--remove-addon", remove_addon is not None)) if on]
    if len(modes) > 1:
        raise Exit(EXIT_USAGE, f"{' and '.join(modes)} exclude one another")
    mode = modes[0] if modes else "install"
    if no_wait and watch_flag:
        raise Exit(EXIT_USAGE, "--no-wait and --watch exclude one another")
    if smoke != accept_eula:
        raise Exit(EXIT_USAGE, "--smoke needs --accept-eula, and --accept-eula applies to --smoke only",
                   hint="The smoke test starts Isaac Sim, which needs NVIDIA's Omniverse licence accepted for that "
                        "process; it is never accepted system-wide.")
    install_only = {"--addons": addons is not None, "--stages": stages is not None, "--repair": repair,
                    "--smoke": smoke, "--start": start}
    if mode != "install":
        wrong = [k for k, v in install_only.items() if v]
        if wrong:
            raise Exit(EXIT_USAGE, f"{', '.join(wrong)} apply to the installation, not to {mode}")
    if follow and mode not in ("--status", "--logs"):
        raise Exit(EXIT_USAGE, "--follow applies to --status and --logs")
    if run_id is not None and mode not in ("--cancel", "--logs"):
        raise Exit(EXIT_USAGE, "--run applies to --cancel and --logs")
    if run_id is not None and not RUN_ID_RE.fullmatch(run_id):
        raise Exit(EXIT_USAGE, f"--run {run_id!r} is not a run id (for example pai-20261218091522-4c1d9e)")
    if (step is not None or lines is not None) and mode != "--logs":
        raise Exit(EXIT_USAGE, "--step and --lines apply to --logs")
    # A step as PAI names it (s90-verify, or verify) or as Run Command shows it (s90_verify).
    if step is not None and step != "all" and not STEP_RE.fullmatch(step_name(step)):
        raise Exit(EXIT_USAGE, f"--step {step!r} is not a step name")
    if dry_run and mode not in ("install", "--remove-addon"):
        raise Exit(EXIT_USAGE, f"--dry-run applies to the installation and --remove-addon, not to {mode}")
    if remove_addon is not None and not ADDON_RE.fullmatch(remove_addon):
        raise Exit(EXIT_USAGE, f"--remove-addon {remove_addon!r} is not an add-on name")
    seconds = _desktop.parse_duration(timeout, "--timeout")
    if seconds < 60:
        raise Exit(EXIT_USAGE, "--timeout must be at least 60s")
    return {"mode": mode, "timeout": seconds, "addons": parse_addons(addons) if addons is not None else [],
            "stages": parse_stages(stages)}


@click.command(name="install")
@click.argument("name", required=False)
@_desktop.uuid_option
@click.option("--addons", default=None, metavar="LIST",
              help="Add-ons after the setup, one at a time: ros2, docker, isaaclab-image (those deployed).")
@click.option("--stages", default=None, metavar="LIST",
              help="Consider only these stages (base, isaacsim, isaaclab, containers, pai); the checks always run.")
@click.option("--repair", is_flag=True, help="Run the selected stages fully again, even when they are up to date.")
@click.option("--smoke", is_flag=True, help="Also start Isaac Sim headless and train a few iterations (needs "
                                            "--accept-eula).")
@click.option("--accept-eula", is_flag=True,
              help="Accept NVIDIA's Omniverse licence for the smoke test's process only (never system-wide).")
@click.option("--start", "start_flag", is_flag=True, help="Start the desktop first if it is stopped.")
@click.option("--dry-run", is_flag=True,
              help="Check and plan; send only the read-only status document, and print the exact requests.")
@click.option("--no-wait", is_flag=True, help="Send the setup and return the run handle (for scripts).")
@click.option("--watch", "watch_flag", is_flag=True, help="Watch the run to its end (default on a terminal).")
@click.option("--timeout", default=WATCH_LIMIT, show_default=True,
              help="Stop watching after this long (90s, 30m, 3h); the run continues on the desktop.")
@click.option("--status", "status_mode", is_flag=True, help="Show what is installed and what runs now.")
@click.option("--follow", is_flag=True, help="With --status or --logs: follow the running job.")
@click.option("--cancel", "cancel_mode", is_flag=True, help="Stop the running (or queued) PAI job.")
@click.option("--run", "run_id", default=None, metavar="RUN_ID", help="With --cancel or --logs: this run.")
@click.option("--logs", "logs_mode", is_flag=True, help="Show the step logs of the last run.")
@click.option("--step", default=None, help="With --logs: this step (for example isaacsim), or all.")
@click.option("--lines", type=click.IntRange(1, 999), default=None, help="With --logs: last N lines (default 200).")
@click.option("--remove-addon", default=None, metavar="ADDON", help="Remove an add-on (for example ros2).")
@_desktop.yes_option
@_desktop.json_option
@click.pass_context
def install_cmd(ctx, name, uuid, addons, stages, repair, smoke, accept_eula, start_flag, dry_run, no_wait,
                watch_flag, timeout, status_mode, follow, cancel_mode, run_id, logs_mode, step, lines, remove_addon,
                yes, as_json):
    """Install or update the PAI software on your desktop (SSM Run Command).

    \b
    Examples:
      pai edh desktop install isaac01
      pai edh desktop install isaac01 --addons ros2,docker
      pai edh desktop install isaac01 --status --follow
      pai edh desktop install isaac01 --logs --step isaacsim
      pai edh desktop install isaac01 --cancel
      pai edh desktop install            (on the desktop itself)

    Uses your own AWS identity (never the desktop's shared role) and your EDH desktop list. Finished stages
    whose revision is unchanged are skipped, so re-running updates only what changed. The PAI documents never
    install a GPU driver, change the kernel or reboot the desktop.
    """
    run = InstallRun(ctx, "desktop.install", as_json)

    def body():
        flags = _validate_flags(addons, stages, repair, smoke, accept_eula, start_flag, dry_run, no_wait,
                                watch_flag, status_mode, follow, cancel_mode, run_id, logs_mode, step, lines,
                                remove_addon, timeout)
        mode = flags["mode"]
        watching = bool(watch_flag or (not no_wait and _terminal() and not run.json))
        run.stream = bool(run.json and (watch_flag or follow))
        target = resolve_target(run, name, uuid)  # the caller's own list first: nothing else for a foreign desktop
        if mode == "--status":
            return _status_mode(run, target, follow, flags["timeout"])
        aws, sw = _open(run, target)
        if mode == "install":
            options = Options(addons=flags["addons"], stages=flags["stages"], repair=repair, smoke=smoke,
                              accept_eula=accept_eula, start=start_flag, dry_run=dry_run, watch=watching,
                              no_wait=no_wait, timeout=flags["timeout"], yes=yes)
            if dry_run and start_flag and _state(run, target) == "stopped":
                return _dry_run_stopped(run, target, sw)
            target, just_started = ensure_running(run, target, start_flag, yes, dry_run)
            target = wait_instance_id(run, target)
            return Installer(run, target, aws, sw).install(options, just_started=just_started)
        if mode == "--logs":  # the log group and the history stay readable while the desktop is stopped
            return Installer(run, wait_instance_id(run, target), aws, sw).logs(run_id, step, lines, follow,
                                                                                flags["timeout"])
        target = wait_instance_id(run, _running_or_refuse(run, target))
        installer = Installer(run, target, aws, sw)
        if mode == "--cancel":
            return installer.cancel(run_id, yes)
        options = Options(dry_run=dry_run, watch=watching, no_wait=no_wait, timeout=flags["timeout"], yes=yes)
        return installer.remove_addon(remove_addon, options)

    def guarded():
        try:
            return body()
        except AwsError as err:  # a safety net: every AWS error ends with the documented exit code
            raise aws_exit(err, "call AWS", run.settings)

    run.execute(guarded)


def _state(run, target) -> str | None:
    return _desktop.live_state(run, target.uuid).get("state") or target.raw.get("session_state")


def _dry_run_stopped(run, target, sw) -> tuple:
    """--dry-run --start on a stopped desktop: a real run starts it first; the plan needs it running."""
    data = {"desktop": target.ref(), "instance_id": target.instance_id, "cluster_id": sw.cluster_id,
            "result": "planned", "dry_run": True, "plan": [], "would_start": True, "log_group": sw.log_group}
    return data, [f"Dry run: {target.name} is stopped. A real run starts it first (--start), waits for EDH's own "
                  "setup, then plans and sends the setup; nothing was sent now."]


def _running_or_refuse(run, target) -> Target:
    state = _state(run, target)
    if state != "running":
        raise InstallExit(EXIT_CONFLICT, f"{target.name} is {state}; this needs a running desktop",
                          hint=f"pai edh desktop start {target.name} --wait", kind="desktop-state")
    return target


def _status_mode(run, target, follow, timeout) -> tuple:
    """--status: the desktop's own status; on a desktop without one's own AWS identity, the local snapshot."""
    state = _state(run, target)
    if state != "running":
        return ({"desktop": target.ref(), "state": state},
                [f"{target.name} is {state}; start it to read its status (pai edh desktop start {target.name} "
                 "--wait)."])
    try:
        aws, sw = _open(run, target)
    except InstallExit as exc:
        if exc.code == EXIT_AUTH and target.here and exc.kind in ("shared-role", "aws-credentials"):
            snapshot = local_status()
            if snapshot is not None:
                run.note("No AWS identity of your own: showing the desktop's local status snapshot, which may be a "
                         "few minutes old. Sign in with your own identity for the live view.")
                view = {"desktop": target.ref(), "source": "local snapshot", **status_view(snapshot, None)}
                return view, status_lines(target, snapshot) + status_table(view)
        raise
    target = wait_instance_id(run, target)
    return Installer(run, target, aws, sw).show_status(follow, timeout)


def register(group: click.Group) -> None:
    """Add `install` to the `pai edh desktop` group (and the group to `pai edh` when it is not there yet)."""
    _desktop.desktop.add_command(install_cmd)
    if "desktop" not in getattr(group, "commands", {}):
        group.add_command(_desktop.desktop)


# ---------------------------------------------------------------------------------------------------------
# `pai edh desktop create NAME --install`
# ---------------------------------------------------------------------------------------------------------

class CreateInstall:
    """The installation part of ``pai edh desktop create NAME --install``.

    ``prepare`` runs before the create (flags, the caller's own AWS identity, the deployed documents), so that
    nothing is created when the installation could not start; ``disk_default`` gives the root volume for
    ``--install`` without ``--disk``; ``after_create`` waits for the new desktop (running, its instance id, EDH's
    own setup through the status document) and then installs.
    """

    def __init__(self, run, options, aws, sw):
        self.run, self.options, self.aws, self.sw = run, options, aws, sw

    @classmethod
    def prepare(cls, run, *, addons=None, smoke=False, accept_eula=False, no_wait=False, watch=False,
                timeout=WATCH_LIMIT) -> "CreateInstall":
        flags = _validate_flags(addons, None, False, smoke, accept_eula, False, False, no_wait, watch, False, False,
                                False, None, False, None, None, None, timeout)
        options = Options(addons=flags["addons"], smoke=smoke, accept_eula=accept_eula, no_wait=no_wait,
                          watch=bool(watch or (not no_wait and _terminal() and not run.json)),
                          timeout=flags["timeout"])
        require_cluster(run)
        aws = Aws(run).open()
        sw = discover(aws, run.settings)
        setup = read_document(aws, sw, "setup")
        check_choices(sw, setup, options)
        build_parameters(run, setup, {"RunId": "pai-check", "Smoke": "yes" if smoke else "no",
                                      "AcceptEula": "yes" if accept_eula else "no"},
                         {"Smoke": "--smoke", "AcceptEula": "--accept-eula"} if smoke else {})
        prepared = cls(run, options, aws, sw)
        prepared._setup = setup
        return prepared

    def disk_default(self, stack=None) -> int:
        """``edh.desktopInstallDiskGb`` (default 200 GiB), within the stack's size and the profile's maximum."""
        size = _int_or_none(getattr(self.run.settings, "desktop_install_disk_gb", None)) or DEFAULT_INSTALL_DISK_GB
        if stack:
            low, high = int(stack.get("root_size_gb") or 0), int(stack.get("max_root_size_gb") or 0)
            if low and size < low:
                size = low
            if high and size > high:
                self.run.warn(f"the profile allows at most {high} GiB; the installation needs about "
                              f"{FIRST_INSTALL_MIN_FREE_GB} GB free")
                size = high
        return size

    def after_create(self, raw, view, lines) -> tuple:
        """Wait for the new desktop, then install; returns create's (view, lines) with the installation added."""
        run = self.run
        target = Target(raw)
        name = target.name
        installer = None

        def setup_sent() -> bool:
            return installer is not None and any(k == "setup" for k, _, _ in installer.desk.sent)

        try:
            run.note(f"Waiting for {name} to run, then for EDH's own setup (often 15-45 minutes), before the PAI "
                     "installation starts.")
            _desktop.wait_for(run, raw, "running", 1800, _desktop.DEFAULT_POLL_SECONDS)
            target = wait_instance_id(run, refresh(run, target), limit=INSTANCE_ID_WAIT * 2)
            installer = Installer(run, target, self.aws, self.sw)
            installer.desk.documents["setup"] = self._setup
            data, install_lines = installer.install(self.options, just_started=True, after_create=True)
        except KeyboardInterrupt:
            raise InstallExit(EXIT_ABORTED, f"desktop {name} was created; interrupted before the setup was sent, so "
                              f"nothing runs on {name}", hint=f"Install later: pai edh desktop install {name}",
                              kind="interrupted", data={"desktop": view})
        except Exit as exc:
            kind = getattr(exc, "kind", None)
            if kind == "detached":
                exc.message = f"desktop {name} was created. {exc.message}"
            elif kind == "interrupted" or not setup_sent():
                exc.message = f"desktop {name} was created, but the installation did not start: {exc.message}"
                exc.hint = exc.hint or f"Install later: pai edh desktop install {name}"
            else:
                exc.message = f"desktop {name} was created, but the installation failed: {exc.message}"
                exc.hint = exc.hint or f"Retry: pai edh desktop install {name}"
            exc.data = {"desktop": view, "install": exc.data}
            raise
        view = dict(view)
        view["install"] = data
        return view, list(lines) + install_lines


# ---------------------------------------------------------------------------------------------------------
# Read-only checks for `pai edh doctor --aws`
# ---------------------------------------------------------------------------------------------------------

def _raw_settings(aws, sw) -> dict:
    """The settings parameter as JSON (what ``parse_settings`` leaves out, such as the runtime library)."""
    try:
        value = ((aws.call("ssm", "get_parameter", Name=sw.parameter) or {}).get("Parameter") or {}).get("Value")
        data = json.loads(value or "{}")
    except (AwsError, TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _runtime_check(aws, sw, raw) -> tuple:
    """``(key, status, message, remediation)`` for the runtime library: the shared code that the setup, add-on and
    image-prepare documents read with the desktop's role and check by SHA-256 (never sent)."""
    key = "software.runtime"
    entry = (raw.get("documents") or {}).get(RUNTIME_KEY) if isinstance(raw.get("documents"), dict) else None
    if not isinstance(entry, dict):
        return (key, "warn", "the settings parameter lists no runtime library: the documents of this deployment "
                "may predate it, or it is incomplete", "Render the documents again and apply edh-on-aws/infra.")
    name, revision = str(entry.get("name") or ""), str(entry.get("revision") or "")
    if not DOC_NAME_RE.fullmatch(name) or not name.endswith(f"-edh-{sw.cluster_id}-desktop-{RUNTIME_KEY}") \
            or not REV_RE.fullmatch(revision):
        return (key, "fail", "the settings parameter names an unexpected runtime library",
                "Apply edh-on-aws/infra again.")
    try:
        described = (aws.call("ssm", "describe_document", Name=name) or {}).get("Document") or {}
        content = (aws.call("ssm", "get_document", Name=name, DocumentVersion=DOCUMENT_VERSION,
                            DocumentFormat="JSON") or {}).get("Content")
    except AwsError as err:
        if err.code in ("InvalidDocument", "ResourceNotFoundException"):
            return (key, "fail", f"the runtime library {name} does not exist: every setup and add-on run would "
                    "refuse", "Apply edh-on-aws/infra again.")
        return (key, "skip", f"the runtime library is not readable with this identity ({err.code})", "")
    status = described.get("Status")
    default, latest = str(described.get("DefaultVersion") or ""), str(described.get("LatestVersion") or "")
    if status != "Active" or default != latest:
        return (key, "fail", f"the runtime library is {status}, default version {default}, latest {latest}",
                "Apply edh-on-aws/infra again; only the PAI deployer changes these documents (OP-A3).")
    try:
        library = json.loads(content or "{}")["mainSteps"][0]["inputs"]["runCommand"][1]
    except (TypeError, ValueError, KeyError, IndexError):
        return (key, "fail", "the runtime library has an unexpected layout", "Apply edh-on-aws/infra again.")
    digest = hashlib.sha256(str(library).encode("utf-8")).hexdigest()
    if not digest.startswith(revision):
        return (key, "fail", f"the runtime library's content does not match its recorded revision {revision}: "
                "every setup and add-on run would refuse it", "Render the documents again and apply "
                "edh-on-aws/infra; never edit a document by hand.")
    return (key, "pass", f"runtime library {revision} Active at its latest version", "")


def software_checks(session, settings) -> list:
    """Checks of the deployed PAI desktop software (read only; for ``pai edh doctor --aws``).

    Returns dicts ``{key, status, message, remediation?, details?}`` with status pass, warn, fail or skip:
    the settings parameter is readable and its schema supported (warnings: no integer release floor, other
    documents not denied to PAI users); every document exists, is Active and its default version is the latest;
    the runtime library exists, is Active at its latest version and its content has the recorded SHA-256 prefix;
    no document is shared with another account or publicly; the setup document's revision matches the parameter;
    the log group exists (with its retention when readable).
    """
    out = []

    def add(key, status, message, remediation="", **details):
        item = {"key": key, "status": status, "message": sanitize(message, 600)}
        if remediation:
            item["remediation"] = remediation
        if details:
            item["details"] = details
        out.append(item)

    class _Run:  # the minimal invocation the helpers need
        def __init__(self):
            self.settings, self.obj, self.warnings = settings, {"aws_session": session}, []

        def warn(self, message):
            self.warnings.append(sanitize(message, 600))

    run = _Run()
    keys = ("software.settings", "software.documents", "software.runtime", "software.sharing", "software.revision",
            "software.logs")
    try:
        aws = Aws(run).open()
    except Exit as exc:
        for key in keys:
            add(key, "skip", f"no usable AWS identity of your own ({exc.message})")
        return out
    try:
        sw = discover(aws, settings)
    except Exit as exc:
        if getattr(exc, "kind", None) == "not-deployed":
            add("software.settings", "warn", "PAI desktop software is not deployed in this account and Region",
                "Apply edh-on-aws/infra with enable_desktop_software=true (one-time setup).")
        else:
            add("software.settings", "fail", exc.message, exc.hint or "")
        for key in keys[1:]:
            add(key, "skip", "needs the settings parameter")
        return out
    raw = _raw_settings(aws, sw)
    notes = []
    floor = raw.get("min_release")
    if not isinstance(floor, int) or isinstance(floor, bool):
        notes.append("it has no integer release floor (min_release), so desktops accept every older document "
                     "version")
    if raw.get("other_documents_denied") is False:
        notes.append("the user policy does not deny other documents (deny_non_pai_documents = false): a PAI user "
                     "with any other ssm:SendCommand grant can run it as root on the desktops")
    if notes:
        add("software.settings", "warn", f"{sw.parameter}: " + "; ".join(notes),
            "Apply edh-on-aws/infra with the defaults (desktop_software_min_release, "
            "desktop_user_policy_options.deny_non_pai_documents = true).", release=sw.release,
            min_release=sw.min_release)
    else:
        add("software.settings", "pass", f"{sw.parameter}: release {sw.release}, {len(sw.documents)} documents, "
            f"log group {sw.log_group}", release=sw.release, min_release=sw.min_release)
    problems, versions = [], {}
    for key, entry in sorted(sw.documents.items()):
        try:
            described = aws.call("ssm", "describe_document", Name=entry["name"]).get("Document") or {}
        except AwsError as err:
            problems.append(f"{key}: {err.code}")
            continue
        status = described.get("Status")
        default, latest = str(described.get("DefaultVersion") or ""), str(described.get("LatestVersion") or "")
        versions[key] = {"default": default, "latest": latest, "status": status}
        if status != "Active":
            problems.append(f"{key} is {status}")
        elif default != latest:
            problems.append(f"{key}: default version {default}, latest {latest}")
    if problems:
        add("software.documents", "fail", "; ".join(problems),
            "Apply edh-on-aws/infra again; only the PAI deployer may change these documents (one-time setup step "
            "OP-A3).", documents=versions)
    else:
        add("software.documents", "pass", f"{len(versions)} documents Active at their latest version",
            documents=versions)
    add(*_runtime_check(aws, sw, raw))
    shared, unreadable = [], 0
    for key, entry in sorted(sw.documents.items()):
        try:
            reply = aws.call("ssm", "describe_document_permission", Name=entry["name"], PermissionType="Share")
        except AwsError:
            unreadable += 1
            continue
        if reply.get("AccountIds") or reply.get("AccountSharingInfoList"):
            shared.append(key)
    if shared:
        add("software.sharing", "fail", "shared with other accounts or publicly: " + ", ".join(shared),
            "PAI desktop documents run as root on desktops; remove the sharing (ssm modify-document-permission).")
    elif unreadable == len(sw.documents):
        add("software.sharing", "skip", "the sharing settings are not readable with this identity")
    else:
        add("software.sharing", "pass", "no document is shared outside this account")
    try:
        setup = read_document(aws, sw, "setup")
    except Exit as exc:
        add("software.revision", "fail", exc.message)
    else:
        if setup.doc_rev and sw.setup_revision and setup.doc_rev != sw.setup_revision:
            add("software.revision", "warn", f"the setup document's revision {setup.doc_rev} differs from the "
                f"settings parameter's {sw.setup_revision}", "Apply edh-on-aws/infra again.")
        else:
            add("software.revision", "pass", f"setup revision {setup.doc_rev or sw.setup_revision or 'unknown'}")
    try:
        aws.call("logs", "describe_log_streams", logGroupName=sw.log_group, limit=1)
    except AwsError as err:
        if err.code == "ResourceNotFoundException":
            add("software.logs", "fail", f"the log group {sw.log_group} does not exist", "Apply edh-on-aws/infra.")
        else:
            add("software.logs", "skip", f"the log group is not readable with this identity ({err.code})")
    else:
        retention = None
        try:
            groups = aws.call("logs", "describe_log_groups", logGroupNamePrefix=sw.log_group, limit=1)
            match = [g for g in groups.get("logGroups") or [] if g.get("logGroupName") == sw.log_group]
            retention = match[0].get("retentionInDays") if match else None
        except AwsError:
            pass
        if retention is None:
            add("software.logs", "pass", f"log group {sw.log_group} exists")
        else:
            add("software.logs", "pass", f"log group {sw.log_group} exists, retention {retention} days")
    for warning in run.warnings:
        add("software.skew", "warn", warning)
    return out
