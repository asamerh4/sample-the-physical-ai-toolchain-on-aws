"""``pai edh batch``: training through the EDH Batch front door.

Commands: ``queues``, ``definitions``, ``submit``, ``list`` (alias ``jobs``), ``show``, ``cancel``, ``logs``.

Every call goes to EDH's ``/api/containers/batch/*`` endpoints with the user's scoped EDH token
(``pai.edh.client``), so no AWS credentials are needed to submit, list or cancel. EDH takes the job owner from
the authenticated session and tags the job with it (``edh:JobOwner``); this module never sends an owner field.
AWS is used only for optional reads with the caller's own credentials (SigV4, default chain): the hourly price
estimate (AWS Price List API) and the job's CloudWatch Logs.

Rules applied before anything is submitted:

- the queue and the job definition must be visible to this EDH cluster (EDH lists them), and the definition
  must suit the queue (platform, single node, no fair-share policy);
- the definition is resolved to one ACTIVE revision and submitted by its revision ARN, never by bare name: the
  submit policy evaluates job-definition tags only on revisions;
- an execution timeout is always sent: without one EDH imposes 24 hours;
- scheduling priority, job attempts, vCPU and memory overrides are never sent;
- environment names or values that look like secrets are refused: environment values are visible in the job
  description to everyone who can see the job.

Catalog definitions (those that carry the ``PAI_CATALOG`` constant of the training-job catalog, see
``pai.edh.cmd_run``) get three more rules, read from the catalog lock: ``--command`` only when the entry allows
command overrides, ``CHECKPOINT_PREFIX`` only under ``edh-runs/<entry>/`` (the entry's job role writes nowhere
else), and the entry's own settings as the documented environment names. ``pai edh run`` is the everyday way to
run catalog entries; these commands stay as the low-level escape hatch.

The submit and cancel calls (``post_job``, ``cancel_job``) are shared with ``pai edh run`` and ``pai edh runs``.

Settings (``config.json`` ``edh.batch``, all optional): ``defaultQueue`` (queue used when ``--queue`` is
omitted), ``namePrefix`` (prefix of the PAI front-door resources, default ``pai-``), ``logGroup``. The
``edh-on-aws`` Terraform prints suitable values: ``terraform output batch_front_door`` (``cli_settings``).

Exit codes are those of ``pai.edh.output``: 0 ok, 1 aborted, 2 usage, 3 auth, 4 not found, 5 EDH error,
6 timeout, 7 transport, 8 conflict, plus 10 (``run-failed``: ``logs --follow`` of a job that failed) and 130
(``interrupted``: Ctrl-C in ``list --watch`` or ``logs --follow``; nothing is cancelled).
"""

from __future__ import annotations

import json
import math
import re
import shlex
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import click

from pai.edh import output, pricing
from pai.edh.client import (
    EdhAuthError,
    EdhError,
    EdhFeatureUnavailable,
    EdhNotLoggedIn,
    EdhTransportError,
)
from pai.edh.config import EdhConfigError
from pai.edh.credentials import redact

API = "/api/containers/batch"

EXIT_OK = output.EXIT_OK
EXIT_ABORTED = output.EXIT_ABORTED
EXIT_USAGE = output.EXIT_USAGE
EXIT_AUTH = output.EXIT_AUTH
EXIT_NOT_FOUND = output.EXIT_NOT_FOUND
EXIT_EDH = output.EXIT_EDH_ERROR
EXIT_TIMEOUT = output.EXIT_TIMEOUT
EXIT_TRANSPORT = output.EXIT_TRANSPORT
EXIT_CONFLICT = output.EXIT_CONFLICT
EXIT_RUN_FAILED = output.EXIT_RUN_FAILED      # a followed run or job failed (error.kind says how)
EXIT_INTERRUPTED = output.EXIT_INTERRUPTED    # Ctrl-C while following; nothing was cancelled
EXIT_NAMES = output.EXIT_NAMES

STATUSES =("SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING", "SUCCEEDED", "FAILED")
TERMINAL = frozenset({"SUCCEEDED", "FAILED"})
DEFAULT_LOG_GROUP = "/aws/batch/job"     # AWS Batch's log group for definitions without their own
DEFAULT_NAME_PREFIX = "pai-"
MAX_SINCE_HOURS = 720                    # the EDH portal offers up to 30 days
MIN_WATCH_SECONDS = 60                   # each EDH listing fans out over every queue and status
LOG_POLL_SECONDS = 5
MIN_TIMEOUT_SECONDS = 60                 # EDH's minimum execution timeout
MAX_DEPENDENCIES = 20                    # AWS Batch limit for dependsOn

# Form fields this module never sends: EDH's priority parameter breaks submission, a submit-time retry
# strategy replaces the definition's rules, definitions are sized for their instance, and the owner always
# comes from the authenticated EDH session.
NEVER_SENT = frozenset({"scheduling_priority", "job_attempts", "vcpus", "memory", "on_behalf_of", "owner", "user"})

_SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASSWORD", re.IGNORECASE)
_SECRET_VALUE = re.compile(
    r"(^|[^A-Za-z0-9])(edh_[A-Za-z0-9!@#$%^&*_=+-]{20,}|hf_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|(AKIA|ASIA)[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY)"
)
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")
_JOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_JOB_ID = re.compile(rf"^{_UUID}$")
_SUBMITTED = re.compile(rf"Job ID: ({_UUID})")
_REQUEST_ID = re.compile(rf"\s*\(Request ID:\s*{_UUID}\)\s*")
_DEF_REF = re.compile(
    r"^(?:arn:aws[a-z-]*:batch:[a-z0-9-]+:[0-9]{12}:job-definition/)?([A-Za-z0-9_-]{1,128})(?::([0-9]{1,9}))?$"
)
_DURATION = re.compile(r"^\s*([0-9]+)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Environment knobs the PAI entrypoints document; other names get a warning (a typo silently does nothing).
# For catalog definitions the entry's own settings and inputs replace this list.
GENERIC_KNOBS = frozenset({
    "TASK", "NUM_ENVS", "MAX_ITERATIONS", "MAX_STEPS", "BATCH_SIZE", "DATASET_S3_URI", "CHECKPOINT_PREFIX",
})
# A catalog entry's job role writes only under its own outputs folder (edh-runs/<entry>/).
CATALOG_OUTPUTS_ROOT = "edh-runs/"


class BatchFailure(Exception):
    """A refusal or failure with its exit code; printed without a traceback.

    ``kind`` refines a run failure (``error.kind``, for example ``oom`` or ``timeout``); ``data`` is printed as
    the envelope's ``data`` next to the error (the final state of a followed run).
    """

    def __init__(self, exit_code, message, *, hint=None, stage=None, edh_status=None, request_id=None, kind=None,
                 data=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.message = message
        self.hint = hint
        self.stage = stage
        self.edh_status = edh_status
        self.request_id = request_id
        self.kind = kind
        self.data = data


# --- output ---------------------------------------------------------------------------------------------


def _scrub(text) -> str:
    """Second redaction layer for anything printed here (EDH error text included)."""
    return redact("" if text is None else str(text))


class _Out:
    """Human output (tables on stdout, messages on stderr) or the pai.edh/v1 envelope (``pai.edh.output``)."""

    def __init__(self, command: str, as_json: bool):
        self.command = command
        self.as_json = as_json
        self.streamed = False  # JSON Lines mode (--watch, --follow): every record, the last one included
        self.warnings: list[str] = []

    @property
    def fmt(self) -> str:
        return "jsonl" if self.streamed else "json"

    def info(self, message: str) -> None:
        if not self.as_json:
            click.echo(_scrub(message), err=True)

    def warn(self, message: str) -> None:
        message = _scrub(message)
        if message in self.warnings:
            return
        self.warnings.append(message)
        if not self.as_json:
            click.secho(f"warning: {message}", fg="yellow", err=True)

    def emit(self, data, human=None) -> None:
        if self.as_json:
            output.emit(data, self.fmt, command=self.command, warnings=self.warnings)
        elif human is not None:
            human(data)

    def emit_line(self, data) -> None:
        """One JSON Lines record (``--watch``, ``--follow``)."""
        self.streamed = True
        output.emit(data, "jsonl", command=self.command, warnings=self.warnings)
        self.warnings = []

    def fail(self, failure: BatchFailure) -> None:
        message = _scrub(failure.message)
        hint = _scrub(failure.hint) if failure.hint else None
        if self.as_json:
            error = {"code": EXIT_NAMES.get(failure.exit_code, "edh-error"), "exit": failure.exit_code,
                     "message": message}
            for key, value in (("kind", failure.kind), ("hint", hint), ("stage", failure.stage),
                               ("edh_status", failure.edh_status), ("edh_request_id", failure.request_id)):
                if value is not None:
                    error[key] = value
            output.emit(failure.data, self.fmt, command=self.command, warnings=self.warnings, error=error, ok=False)
        else:
            click.secho(f"error: {message}", fg="red", err=True)
            if hint:
                click.echo(hint, err=True)
            if failure.request_id:
                click.echo(f"EDH request id: {failure.request_id}", err=True)


def _table(rows: list[dict], columns: list[tuple[str, str]]) -> None:
    if not rows:
        return
    cells = [[("" if r.get(key) is None else str(r.get(key))) for key, _ in columns] for r in rows]
    widths = [max(len(title), *(len(c[i]) for c in cells)) for i, (_, title) in enumerate(columns)]
    click.echo("  ".join(title.ljust(widths[i]) for i, (_, title) in enumerate(columns)).rstrip())
    for c in cells:
        click.echo(_scrub("  ".join(c[i].ljust(widths[i]) for i in range(len(columns))).rstrip()))


# --- session and error mapping -------------------------------------------------------------------------


def _obj(ctx: click.Context) -> dict:
    obj = ctx.find_object(dict)
    return obj if isinstance(obj, dict) else {}


def _json_mode(ctx: click.Context, flag: bool) -> bool:
    return output.resolve_format(bool(flag or _obj(ctx).get("json"))) == "json"


def _session(ctx: click.Context):
    """Settings and client; ``pai edh`` (and tests) may hand in ready ones as ctx.obj settings/client/store."""
    obj = _obj(ctx)
    settings, client = obj.get("settings"), obj.get("client")
    if settings is None:
        from pai.edh.config import load_settings

        settings = load_settings(cluster_id=obj.get("cluster_id"))
    if client is None:
        from pai.edh.client import EdhClient

        # The client finds the token in the layered store and renews it when it gets close to expiry.
        client = EdhClient(settings, store=obj.get("store"))
    obj["settings"], obj["client"] = settings, client
    return settings, client


def _edh_text(exc) -> str:
    text = getattr(exc, "message", None) or str(exc)
    return _REQUEST_ID.sub(" ", str(text)).strip()


def _edh_failure(exc) -> BatchFailure | None:
    """Map an exception of the shared client or settings to a BatchFailure (None: not one of ours)."""
    if isinstance(exc, BatchFailure):
        return exc
    if isinstance(exc, EdhConfigError):
        return BatchFailure(EXIT_USAGE, str(exc), stage="settings",
                            hint="Check the edh block in config.json, or run `pai edh login`.")
    if isinstance(exc, EdhError):
        try:
            code = int(exc.exit_code)  # the client's own classification
        except (TypeError, ValueError):
            code = EXIT_EDH
        failure = BatchFailure(code, _edh_text(exc), stage="edh", edh_status=exc.status, request_id=exc.request_id)
        if isinstance(exc, EdhFeatureUnavailable):
            failure.hint = ("Your EDH user may not use the AWS Batch pages yet: ask an EDH administrator to add you "
                            "to the AllowedUsers overlay (one-time setup step OP-C5).")
        elif isinstance(exc, EdhNotLoggedIn):
            failure.hint = "Sign in once with `pai edh login`."
        elif isinstance(exc, EdhAuthError):
            failure.hint = "Sign in again with `pai edh login`; the token must allow the Batch paths."
        elif isinstance(exc, EdhTransportError):
            failure.hint = ("Check the EDH endpoint, your network path to it and the TLS settings "
                            "(edh.caBundle or edh.tlsPinSha256).")
        return failure
    if isinstance(exc, ValueError):  # the client refuses invalid parameters and owner fields this way
        return BatchFailure(EXIT_USAGE, str(exc))
    if isinstance(exc, TimeoutError):
        return BatchFailure(EXIT_TIMEOUT, f"EDH did not answer in time: {exc}")
    return None


def _store_warnings(client, out: _Out) -> None:
    """Surface what the token store noted (for example a refused renewal)."""
    for message in list(getattr(getattr(client, "store", None), "warnings", None) or []):
        out.warn(message)


def _user(settings, client) -> str | None:
    """The signed-in EDH user (the token's user once a call has been made)."""
    return getattr(client, "user", None) or getattr(settings, "user", None)


def _run(ctx: click.Context, command: str, as_json: bool, body) -> None:
    out = _Out(command, _json_mode(ctx, as_json))
    client = None
    code = EXIT_OK
    try:
        settings, client = _session(ctx)
        data, human = body(out, settings, client)
        _store_warnings(client, out)
        out.emit(data, human)
    except click.exceptions.Exit:
        raise
    except (click.Abort, KeyboardInterrupt):
        out.fail(BatchFailure(EXIT_ABORTED, "aborted; nothing more was sent"))
        code = EXIT_ABORTED
    except Exception as exc:  # noqa: BLE001 - known failures become exit codes; anything else propagates
        failure = _edh_failure(exc)
        if failure is None:
            raise
        _store_warnings(client, out)
        out.fail(failure)
        code = failure.exit_code
    ctx.exit(code)


# --- EDH reads ------------------------------------------------------------------------------------------


def _list_of(reply, what: str) -> list:
    if not isinstance(reply, list):
        raise BatchFailure(EXIT_EDH, f"unexpected EDH reply for {what}: expected a list", stage="edh")
    return [item for item in reply if isinstance(item, dict)]


def visible_queues(client) -> list[dict]:
    """Queues EDH lists for this cluster: tagged edh:visibility:<cluster_id>=true, VALID and ENABLED."""
    return _list_of(client.request("GET", f"{API}/job_queue"), "job queues")


def visible_definitions(client, name: str | None = None) -> list[dict]:
    """ACTIVE job-definition revisions EDH lists for this cluster (every revision, not only the latest)."""
    params = {"status": "ACTIVE"}
    if name:
        params["job_definition"] = name
    return _list_of(client.request("GET", f"{API}/job_definition", params=params), "job definitions")


def own_jobs(client, since_seconds: int, status: str | None = None, queue: str | None = None) -> list[dict]:
    """The caller's jobs (EDH filters by the edh:JobOwner tag of the authenticated user), newest first."""
    params = {"time_range": _hours(since_seconds)}
    if status:
        params["job_status"] = status
    if queue:
        params["job_queue"] = queue
    return _list_of(client.request("GET", f"{API}/jobs", params=params), "jobs")


def _find_job(client, settings, job_id: str, since_seconds: int, queue: str | None) -> dict:
    if not _JOB_ID.match(job_id or ""):
        raise BatchFailure(EXIT_USAGE, f"{job_id!r} is not an AWS Batch job id (a UUID)")
    queues = [queue] if queue else [None]
    default_queue = _batch_setting(settings, "default_queue")
    if not queue and default_queue:
        # EDH's default listing skips DISABLED queues; naming the queue lists it anyway.
        queues.append(default_queue)
    for q in queues:
        for job in own_jobs(client, since_seconds, queue=q):
            if job.get("jobId") == job_id:
                return job
    raise BatchFailure(
        EXIT_NOT_FOUND,
        f"job {job_id} is not among your jobs created in the last {_human_duration(since_seconds)}",
        hint="EDH lists only your own jobs. Widen the window with --since (for example --since 7d) or name the "
             "queue with --queue.")


# --- helpers --------------------------------------------------------------------------------------------


def _batch_setting(settings, key: str):
    block = getattr(settings, "batch", None) or {}
    value = block.get(key) if isinstance(block, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else value


def _name_prefix(settings) -> str:
    return _batch_setting(settings, "name_prefix") or DEFAULT_NAME_PREFIX


def _is_pai(resource: dict, settings) -> bool:
    tags = resource.get("tags") or {}
    name = resource.get("jobQueueName") or resource.get("jobDefinitionName") or ""
    return str(tags.get("pai:protected", "")).lower() == "true" and name.startswith(_name_prefix(settings))


def _seconds(text: str, default_unit: str, flag: str) -> int:
    m = _DURATION.match(str(text))
    if not m:
        raise BatchFailure(EXIT_USAGE, f"{flag}: {text!r} is not a duration such as 90s, 30m, 2h or 7d")
    return int(m.group(1)) * _UNIT_SECONDS[(m.group(2) or default_unit).lower()]


def _since(text: str, flag: str = "--since") -> int:
    seconds = _seconds(text, "h", flag)
    if seconds <= 0 or _hours(seconds) > MAX_SINCE_HOURS:
        raise BatchFailure(EXIT_USAGE, f"{flag} must be between 1h and {MAX_SINCE_HOURS // 24}d")
    return seconds


def _hours(seconds: int) -> int:
    return max(1, math.ceil(seconds / 3600))


def _human_duration(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds % 86400 == 0 and seconds >= 86400:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0 and seconds >= 3600:
        return f"{seconds // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s" if seconds % 60 else f"{seconds // 60}m"
    return f"{seconds}s"


def _iso(epoch_ms) -> str | None:
    if not isinstance(epoch_ms, (int, float)) or epoch_ms <= 0:
        return None
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _arn_name(arn) -> str | None:
    return str(arn).rsplit("/", 1)[-1] if arn else None


def _arn_region(arn) -> str | None:
    parts = str(arn or "").split(":")
    return parts[3] if len(parts) > 5 and parts[3] else None


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _short_image(image) -> str:
    """Repository path and a digest prefix, without the registry host (which carries the account id)."""
    if not image:
        return ""
    first, _, rest = str(image).partition("/")
    path = rest if rest and ("." in first or ":" in first or first == "localhost") else str(image)
    if "@sha256:" in path:
        repo, digest = path.split("@sha256:", 1)
        return f"{repo}@sha256:{digest[:12]}"
    return path


def _console_url(region: str, group: str, stream: str | None) -> str:
    def enc(value: str) -> str:
        return quote(quote(value, safe=""), safe="").replace("%", "$")

    url = (f"https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}"
           f"#logsV2:log-groups/log-group/{enc(group)}")
    return f"{url}/log-events/{enc(stream)}" if stream else url


# --- projections (allow-lists: nothing else from EDH's replies is printed) -------------------------------


def queue_view(queue: dict, settings) -> dict:
    order = sorted(queue.get("computeEnvironmentOrder") or [], key=lambda c: c.get("order", 0))
    return {
        "name": queue.get("jobQueueName"),
        "state": queue.get("state"),
        "status": queue.get("status"),
        "priority": queue.get("priority"),
        "type": queue.get("jobQueueType"),
        "has_scheduling_policy": bool(queue.get("schedulingPolicyArn")),
        "compute_environments": [_arn_name(c.get("computeEnvironment")) for c in order],
        "pai": _is_pai(queue, settings),
        "arn": queue.get("jobQueueArn"),
    }


def definition_view(definition: dict, settings) -> dict:
    container = definition.get("containerProperties") or {}
    resources = {r.get("type"): r.get("value") for r in container.get("resourceRequirements") or []}
    tags = definition.get("tags") or {}
    return {
        "name": definition.get("jobDefinitionName"),
        "revision": definition.get("revision"),
        "type": definition.get("type"),
        "multinode": definition.get("type") == "multinode" or bool(definition.get("nodeProperties")),
        "platform": ",".join(definition.get("platformCapabilities") or ["EC2"]),
        "image": container.get("image"),
        "vcpus": _num(resources.get("VCPU", container.get("vcpus"))),
        "memory_mib": _num(resources.get("MEMORY", container.get("memory"))),
        "gpus": _num(resources.get("GPU")) or 0,
        "timeout_seconds": (definition.get("timeout") or {}).get("attemptDurationSeconds"),
        "retry_attempts": (definition.get("retryStrategy") or {}).get("attempts"),
        "propagate_tags": bool(definition.get("propagateTags")),
        "instance_type": tags.get("pai:instance-type"),
        "workload": tags.get("pai:workload"),
        "default_queue": tags.get("pai:queue") or None,
        "pai": _is_pai(definition, settings),
        "arn": definition.get("jobDefinitionArn"),
    }


def job_view(job: dict) -> dict:
    container = job.get("container") or {}
    options = (container.get("logConfiguration") or {}).get("options") or {}
    stream = container.get("logStreamName")
    started, stopped = job.get("startedAt"), job.get("stoppedAt")
    duration = None
    if isinstance(started, (int, float)) and started > 0:
        end = stopped if isinstance(stopped, (int, float)) and stopped > 0 else time.time() * 1000
        duration = max(0, int((end - started) / 1000))
    attempts = []
    for attempt in job.get("attempts") or []:
        detail = attempt.get("container") or {}
        attempts.append({"exit_code": detail.get("exitCode"),
                         "reason": detail.get("reason") or attempt.get("statusReason")})
    definition = _arn_name(job.get("jobDefinition"))
    return {
        "id": job.get("jobId"),
        "name": job.get("jobName"),
        "queue": job.get("jobQueueName") or _arn_name(job.get("jobQueue")),
        "definition": definition,
        "status": job.get("status"),
        "status_reason": job.get("statusReason"),
        "created_at": _iso(job.get("createdAt")),
        "started_at": _iso(started),
        "stopped_at": _iso(stopped),
        "duration_seconds": duration,
        "attempts": attempts,
        "log_group": (options.get("awslogs-group") or DEFAULT_LOG_GROUP) if stream or options else None,
        "log_stream": stream,
        "owner": (job.get("tags") or {}).get("edh:JobOwner"),
        "region": _arn_region(job.get("jobArn")),
        "timeout_seconds": (job.get("timeout") or {}).get("attemptDurationSeconds"),
        "env_keys": sorted({e.get("name") for e in container.get("environment") or [] if e.get("name")}),
        "array_size": (job.get("arrayProperties") or {}).get("size"),
        "depends_on": [d.get("jobId") for d in job.get("dependsOn") or [] if d.get("jobId")],
    }


def failure_kind(job: dict) -> str:
    """How a FAILED AWS Batch job failed (``error.kind``), from AWS Batch's reasons and the last exit code.

    The run contract exits 64 when the run id is taken and 124 at its soft deadline; 137 is a SIGKILL (usually
    out of memory); a queue's MISCONFIGURATION cancel means the job could never be placed.
    """
    reason = str(job.get("statusReason") or "")
    attempts = [a for a in job.get("attempts") or [] if isinstance(a, dict)]
    last = attempts[-1] if attempts else {}
    container = last.get("container") or {}
    exit_code = container.get("exitCode", (job.get("container") or {}).get("exitCode"))
    detail = " ".join(str(x) for x in (container.get("reason"), (job.get("container") or {}).get("reason"),
                                       last.get("statusReason")) if x)
    lowered = reason.lower()
    if "MISCONFIGURATION:" in reason:
        return "unschedulable"
    if lowered.startswith("dependent job"):
        return "dependency-failed"
    if exit_code == 64:
        return "run-id-conflict"
    if exit_code == 124 or "duration exceeded" in lowered or "duration exceeded" in detail.lower():
        return "timeout"
    if "OutOfMemoryError" in detail or exit_code == 137:
        return "oom"
    if "CannotPullContainer" in detail or "CannotPullContainer" in reason:
        return "image-pull"
    if reason.startswith("Host EC2") or str(last.get("statusReason") or "").startswith("Host EC2"):
        return "host-terminated"
    if exit_code == 143 or "cancel" in lowered or "terminated by user" in lowered:
        return "cancelled"
    return "exit-code"


# --- submit: resolution and checks ----------------------------------------------------------------------


def resolve_definition(client, ref: str) -> dict:
    """One ACTIVE, visible revision for NAME or NAME:REVISION; fails closed (exit 4) otherwise."""
    m = _DEF_REF.match((ref or "").strip())
    if not m:
        raise BatchFailure(EXIT_USAGE, f"--definition {ref!r}: use NAME or NAME:REVISION (as listed by "
                                       "`pai edh batch definitions`)")
    name, revision = m.group(1), m.group(2)
    revisions = [d for d in visible_definitions(client, name)
                 if d.get("jobDefinitionName") == name and d.get("status", "ACTIVE") == "ACTIVE"
                 and isinstance(d.get("revision"), int)]
    if not revisions:
        raise BatchFailure(EXIT_NOT_FOUND, f"job definition {name} has no ACTIVE revision visible to this EDH "
                                           "cluster", hint="List what you can use: pai edh batch definitions")
    if revision is None:
        chosen = max(revisions, key=lambda d: d["revision"])
    else:
        chosen = next((d for d in revisions if d["revision"] == int(revision)), None)
        if chosen is None:
            active = ", ".join(str(d["revision"]) for d in sorted(revisions, key=lambda d: d["revision"]))
            raise BatchFailure(EXIT_NOT_FOUND, f"revision {revision} of {name} is not ACTIVE (ACTIVE: {active})")
    arn = str(chosen.get("jobDefinitionArn") or "")
    if not arn.endswith(f":job-definition/{name}:{chosen['revision']}"):
        raise BatchFailure(EXIT_NOT_FOUND, f"EDH listed {name} without its revision ARN; refusing to submit by "
                                           "bare name (the submit policy evaluates revisions only)")
    return chosen


def resolve_queue(queues: list[dict], requested: str | None, definition: dict, settings, out: _Out) -> dict:
    by_name = {q.get("jobQueueName"): q for q in queues}
    by_arn = {q.get("jobQueueArn"): q for q in queues}
    if requested:
        queue = by_name.get(requested) or by_arn.get(requested)
        if queue is None:
            raise BatchFailure(EXIT_NOT_FOUND, f"job queue {requested} is not visible to this EDH cluster (or not "
                                               "VALID and ENABLED)", hint="List what you can use: pai edh batch queues")
        return queue
    tagged = (definition.get("tags") or {}).get("pai:queue")
    if tagged:
        if tagged in by_name:
            return by_name[tagged]
        out.warn(f"the definition's default queue {tagged} is not visible; choosing another")
    configured = _batch_setting(settings, "default_queue")
    if configured:
        if configured in by_name:
            return by_name[configured]
        raise BatchFailure(EXIT_NOT_FOUND, f"edh.batch.defaultQueue {configured} is not visible to this EDH cluster",
                           hint="List what you can use: pai edh batch queues")
    pai = [q for q in queues if _is_pai(q, settings)]
    if len(pai) == 1:
        return pai[0]
    if len(queues) == 1:
        return queues[0]
    names = ", ".join(sorted(str(q.get("jobQueueName")) for q in (pai or queues))) or "none"
    if not queues:
        raise BatchFailure(EXIT_NOT_FOUND, "no job queue is visible to this EDH cluster",
                           hint="The PAI administrator enables the front door in edh-on-aws "
                                "(enable_batch_front_door = true).")
    raise BatchFailure(EXIT_USAGE, f"several job queues are visible ({names}); pass --queue",
                       hint="Or set edh.batch.defaultQueue in config.json.")


def check_compatible(queue: dict, definition: dict) -> None:
    view_name = definition.get("jobDefinitionName")
    if definition.get("type") == "multinode" or definition.get("nodeProperties"):
        raise BatchFailure(EXIT_USAGE, f"{view_name} is a multi-node definition; EDH can submit single-node "
                                       "definitions only (it sends container overrides only)")
    if queue.get("schedulingPolicyArn"):
        raise BatchFailure(EXIT_USAGE, f"queue {queue.get('jobQueueName')} has a fair-share scheduling policy; "
                                       "EDH sends no share identifier, so AWS Batch would refuse the job")
    queue_type = queue.get("jobQueueType")
    platforms = definition.get("platformCapabilities") or ["EC2"]
    expected = {"ECS": "EC2", "ECS_FARGATE": "FARGATE"}.get(queue_type) if queue_type else None
    if queue_type and expected is None:
        raise BatchFailure(EXIT_USAGE, f"queue {queue.get('jobQueueName')} is a {queue_type} queue; EDH submits "
                                       "container jobs to ECS (EC2 or Fargate) queues only")
    if expected and expected not in platforms:
        raise BatchFailure(EXIT_USAGE, f"{view_name} runs on {','.join(platforms)} but queue "
                                       f"{queue.get('jobQueueName')} is a {queue_type} queue; pick a matching queue")


def catalog_marker(definition: dict) -> str | None:
    """The ``PAI_CATALOG`` constant (``v1/<version>/<12 hex>``) of a definition rendered from the job catalog."""
    for item in (definition.get("containerProperties") or {}).get("environment") or []:
        if isinstance(item, dict) and item.get("name") == "PAI_CATALOG":
            return str(item.get("value") or "").strip() or None
    return None


def catalog_entry_for(definition: dict, obj: dict, settings):
    """``(entry, is_catalog)`` for a job definition.

    ``is_catalog`` is True for definitions rendered from the job catalog (they carry ``PAI_CATALOG``). ``entry``
    is the lock's entry of the definition's ``pai:workload``, or None when the lock cannot be read or does not
    know it; callers fail closed where the entry's policy matters.
    """
    if catalog_marker(definition) is None:
        return None, False
    workload = (definition.get("tags") or {}).get("pai:workload")
    try:
        from pai.edh import cmd_run  # lazy: cmd_run imports this module

        catalog = cmd_run.load_catalog(obj, settings)
    except Exception:  # noqa: BLE001 - no readable lock: the caller fails closed
        return None, True
    return catalog.entries.get(workload), True


def entry_env_names(entry) -> set:
    """The environment names a catalog entry documents: its settings and its inputs."""
    names = {str(spec.get("env")) for spec in entry.settings.values() if spec.get("env")}
    for spec in entry.inputs.values():
        names.update(str(spec.get(k)) for k in ("env", "env_bucket", "env_prefix") if spec.get(k))
    return names


def parse_env(pairs, definition: dict, out: _Out, entry=None) -> list[dict]:
    known = entry_env_names(entry) if entry is not None else set(GENERIC_KNOBS)
    for item in (definition.get("containerProperties") or {}).get("environment") or []:
        if item.get("name"):
            known.add(item["name"])
    env, seen = [], set()
    for pair in pairs or ():
        name, sep, value = str(pair).partition("=")
        if not sep or not name:
            raise BatchFailure(EXIT_USAGE, f"--env {pair!r}: use NAME=VALUE")
        if not _ENV_NAME.match(name):
            raise BatchFailure(EXIT_USAGE, f"--env {name!r} is not a valid environment variable name")
        if name.startswith("AWS_BATCH_"):
            raise BatchFailure(EXIT_USAGE, f"--env {name}: AWS_BATCH_* names are reserved for AWS Batch")
        if _SECRET_NAME.search(name) or _SECRET_VALUE.search(value):
            raise BatchFailure(
                EXIT_USAGE, f"--env {name}: looks like a secret. Environment values are visible in the job "
                            "description to everyone who can see the job",
                hint="Secrets reach a job only through its definition's secrets (AWS Secrets Manager), set by the "
                     "PAI administrator.")
        if name in seen:
            raise BatchFailure(EXIT_USAGE, f"--env {name} is given twice")
        seen.add(name)
        if name not in known:
            out.warn(f"{name} is not a documented setting of {definition.get('jobDefinitionName')}; "
                     "check the spelling, an unknown name does nothing")
        env.append({"name": name, "value": value})
    return env


def check_checkpoint_prefix(env: list[dict], definition: dict) -> None:
    """Catalog definitions: CHECKPOINT_PREFIX must stay under ``edh-runs/<entry>/``, the only folder the entry's
    job role may write (the upload would be denied anywhere else)."""
    if catalog_marker(definition) is None:
        return
    workload = (definition.get("tags") or {}).get("pai:workload")
    required = f"{CATALOG_OUTPUTS_ROOT}{workload}/" if workload else None
    for item in env:
        if item["name"] == "CHECKPOINT_PREFIX" and required and not item["value"].startswith(required):
            raise BatchFailure(EXIT_USAGE, f"CHECKPOINT_PREFIX must start with {required} for {workload} jobs: "
                                           "the job role may write only there, so the upload would be denied",
                               hint=f"Or run the entry with its own outputs folder: pai edh run {workload}")


def default_job_name(definition_name: str, user: str | None, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    raw = f"{definition_name}-{user or 'user'}-{now.strftime('%Y%m%d%H%M%S')}"
    name = re.sub(r"[^A-Za-z0-9_-]", "-", raw)
    if not name[:1].isalnum():
        name = "j" + name
    return name[:128]


def hourly_price_usd(instance_type: str, region: str, settings, client=None) -> float | None:
    """On-Demand Linux price per hour: the AWS Price List API (SigV4), else EDH's pricing endpoint with the EDH
    token (``client``); None when neither answers.

    The query and parsing are shared with the desktop commands (``pai.edh.pricing``); the session comes from
    this module's ``aws_session`` so that one AWS sign-in serves both prices and logs.
    """
    return pricing.hourly_price_usd(instance_type, region, settings, session=aws_session(settings, region),
                                    client=client)


def aws_session(settings, region: str | None):
    """A boto3 session with the caller's own credentials, or None when there are none."""
    try:
        import boto3

        session = boto3.Session(profile_name=getattr(settings, "aws_profile", None) or None,
                                region_name=region or getattr(settings, "region", None))
        return session if session.get_credentials() is not None else None
    except Exception:  # noqa: BLE001 - missing profile, broken config: treated as "no credentials"
        return None


def _interactive() -> bool:
    return sys.stdin.isatty()


def _confirm(out: _Out, yes: bool, question: str) -> None:
    if yes:
        return
    if out.as_json or not _interactive():
        raise BatchFailure(EXIT_USAGE, "confirmation needed: run interactively or pass --yes")
    if not click.confirm(question, default=False, err=True):
        raise BatchFailure(EXIT_ABORTED, "not confirmed; nothing was changed")


# --- the shared write calls (also used by `pai edh run` and `pai edh runs`) -----------------------------------


def find_job_id_by_name(client, name: str, queue: str | None = None, since_seconds: int = 3600) -> str | None:
    """The job id of the caller's own job with this name (newest first), or None; best effort."""
    try:
        found = [j for j in own_jobs(client, since_seconds, queue=queue) if j.get("jobName") == name]
    except Exception:  # noqa: BLE001 - a lookup after a lost reply must not hide the original failure
        return None
    return found[0].get("jobId") if found else None


def post_job(client, form: dict, out: _Out, *, queue: str | None = None, lost_hint: str | None = None,
             refused_hint: str | None = None) -> str:
    """Submit one job through EDH (``POST /api/containers/batch/job``) and return its job id.

    The POST is never retried: EDH has no idempotency key. After a lost reply (timeout or transport error) the job
    is looked up by its name in the caller's own listing before anyone submits again. EDH replies with a sentence
    that carries the job id; without one the name lookup decides. ``NEVER_SENT`` fields are refused.
    """
    name = form.get("job_name")
    if NEVER_SENT & set(form):  # defence in depth: these fields must never reach EDH
        raise BatchFailure(EXIT_USAGE, f"refusing to send {sorted(NEVER_SENT & set(form))}")
    reply, job_id = None, None
    try:
        reply = client.request("POST", f"{API}/job", form=form)
    except Exception as exc:  # noqa: BLE001 - map, and add the usual causes to EDH's generic submit error
        failure = _edh_failure(exc)
        if failure is None:
            raise
        if failure.exit_code in (EXIT_TIMEOUT, EXIT_TRANSPORT):
            job_id = find_job_id_by_name(client, name, queue)  # the request may have reached EDH
            if job_id is None:
                failure.hint = lost_hint or (f"The job may still have been submitted. Check with `pai edh batch list "
                                             f"--since 1h` (job name {name}) before submitting again.")
        elif failure.exit_code == EXIT_EDH and "submit" in failure.message.lower():
            failure.hint = refused_hint or (
                "AWS Batch refused the job. Usual causes: the PAI submit policy is not attached to EDH's controller "
                "role yet (one-time setup step OP-I2), a --depends-on job does not exist, or the definition's image "
                "or roles are missing. Run `pai edh doctor`.")
        failure.stage = "submit"
        if job_id is None:
            raise failure from None
        out.warn(f"EDH's reply was lost ({failure.message}); found the submitted job by its name")
    if job_id is None:
        match = _SUBMITTED.search(reply if isinstance(reply, str) else json.dumps(reply, default=str))
        job_id = match.group(1) if match else find_job_id_by_name(client, name, queue)
    if job_id is None:
        raise BatchFailure(EXIT_EDH, "the job was submitted but EDH returned no job id",
                           hint=lost_hint or f"Find it with: pai edh batch list --since 1h (job name {name})",
                           stage="submit")
    return job_id


def cancel_reason(reason: str | None, user: str | None) -> str:
    text = reason if reason is not None else "Cancelled with pai edh" + (f" by {user}" if user else "")
    return " ".join(str(text).split())[:256]


def cancel_job(client, job_id: str, reason: str) -> None:
    """Terminate one of the caller's jobs (``DELETE /api/containers/batch/job``); EDH checks the owner again.

    Callers pass only job ids found in the caller's own listing. EDH's "not found" and ownership refusals exit 4.
    """
    try:
        client.request("DELETE", f"{API}/job", form={"job_id": job_id, "reason": reason})
    except Exception as exc:  # noqa: BLE001
        failure = _edh_failure(exc)
        if failure is None:
            raise
        lowered = failure.message.lower()
        if "not found" in lowered or "belong" in lowered:
            failure.exit_code = EXIT_NOT_FOUND
        raise failure from None


# --- commands -------------------------------------------------------------------------------------------

_json_option = click.option("--json", "as_json", is_flag=True, help="Print one pai.edh/v1 JSON document.")


@click.group(name="batch")
def batch():
    """Training through the EDH Batch front door.

    Submit, follow and cancel PAI jobs with your EDH login: no AWS credentials needed. EDH records you as the
    owner of every job you submit and shows you only your own jobs.

    \b
    Quick start:
      pai edh batch definitions
      pai edh batch submit --definition pai-dev-gpu-check
      pai edh batch list
      pai edh batch logs <job-id> --follow
    """


@batch.command("queues")
@_json_option
@click.pass_context
def queues_cmd(ctx, as_json):
    """List the job queues this EDH cluster may submit to."""

    def body(out, settings, client):
        views = [queue_view(q, settings) for q in visible_queues(client)]
        for v in views:
            if v["has_scheduling_policy"]:
                out.warn(f"queue {v['name']} has a scheduling policy: EDH sends no share identifier, so "
                         "submissions to it fail")
        if not views:
            out.warn("no job queue is visible to this EDH cluster")

        def human(data):
            _table([dict(v, pai="yes" if v["pai"] else "", compute_environments=",".join(
                str(c) for c in v["compute_environments"])) for v in data["queues"]],
                [("name", "NAME"), ("state", "STATE"), ("status", "STATUS"), ("priority", "PRIORITY"),
                 ("type", "TYPE"), ("pai", "PAI"), ("compute_environments", "COMPUTE ENVIRONMENTS")])

        return {"queues": views}, human

    _run(ctx, "batch.queues", as_json, body)


@batch.command("definitions")
@click.option("--all-revisions", is_flag=True, help="Show every ACTIVE revision, not only the latest.")
@_json_option
@click.pass_context
def definitions_cmd(ctx, all_revisions, as_json):
    """List the job definitions this EDH cluster may submit (latest ACTIVE revision of each)."""

    def body(out, settings, client):
        views = [definition_view(d, settings) for d in visible_definitions(client)]
        if not all_revisions:
            latest = {}
            for v in views:
                if v["name"] not in latest or (v["revision"] or 0) > (latest[v["name"]]["revision"] or 0):
                    latest[v["name"]] = v
            views = list(latest.values())
        views.sort(key=lambda v: (not v["pai"], str(v["name"]), -(v["revision"] or 0)))
        for v in views:
            if v["multinode"]:
                out.warn(f"{v['name']} is a multi-node definition; EDH cannot submit it")
            if not v["timeout_seconds"]:
                out.warn(f"{v['name']} has no timeout; pass --timeout when you submit it")

        def human(data):
            _table([dict(v, image=_short_image(v["image"]), timeout=_human_duration(v["timeout_seconds"]),
                         memory=f"{v['memory_mib']} MiB" if v["memory_mib"] else "")
                    for v in data["definitions"]],
                   [("name", "NAME"), ("revision", "REV"), ("gpus", "GPUS"), ("vcpus", "VCPUS"),
                    ("memory", "MEMORY"), ("timeout", "TIMEOUT"), ("instance_type", "INSTANCE"),
                    ("default_queue", "QUEUE"), ("platform", "PLATFORM"), ("image", "IMAGE")])

        return {"definitions": views}, human

    _run(ctx, "batch.definitions", as_json, body)


@batch.command("submit")
@click.option("--definition", "definition_ref", required=True, metavar="NAME[:REV]",
              help="Job definition (latest ACTIVE revision unless :REV is given).")
@click.option("--queue", metavar="NAME", help="Job queue. Default: the definition's queue, edh.batch.defaultQueue, "
                                              "or the only PAI queue.")
@click.option("--name", "job_name", metavar="NAME", help="Job name. Default: <definition>-<user>-<UTC time>.")
@click.option("--env", "env_pairs", multiple=True, metavar="NAME=VALUE",
              help="Environment override; repeatable. Never secrets: values are visible in the job description.")
@click.option("--command", "command_text", metavar="TEXT",
              help="Replace the definition's command (split like a shell command; nothing runs locally).")
@click.option("--gpus", type=int, help="GPUs for the job (at most the definition's own value).")
@click.option("--timeout", "timeout_text", metavar="DURATION",
              help="Per-attempt timeout such as 30m or 2h (seconds without a unit). Default: the definition's.")
@click.option("--array-size", type=int, help="Submit an array job with this many children (2-10000).")
@click.option("--depends-on", "depends_on", multiple=True, metavar="JOB_ID",
              help="Start only after this job succeeds; repeatable.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def submit_cmd(ctx, definition_ref, queue, job_name, env_pairs, command_text, gpus, timeout_text, array_size,
               depends_on, yes, as_json):
    """Submit a job through the EDH Batch front door."""

    def body(out, settings, client):
        definition = resolve_definition(client, definition_ref)
        view = definition_view(definition, settings)
        target = resolve_queue(visible_queues(client), queue, definition, settings, out)
        check_compatible(target, definition)
        if not view["pai"]:
            out.warn(f"{view['name']} is not a PAI front-door definition (no pai:protected tag under the "
                     f"{_name_prefix(settings)} prefix)")

        if timeout_text:
            timeout = _seconds(timeout_text, "s", "--timeout")
        elif view["timeout_seconds"]:
            timeout = int(view["timeout_seconds"])
        else:
            raise BatchFailure(EXIT_USAGE, f"{view['name']} has no timeout: pass --timeout (for example "
                                           "--timeout 30m); without one EDH applies 24 hours")
        if timeout < MIN_TIMEOUT_SECONDS:
            raise BatchFailure(EXIT_USAGE, f"--timeout must be at least {MIN_TIMEOUT_SECONDS} seconds")

        entry, is_catalog = catalog_entry_for(definition, _obj(ctx), settings)
        if is_catalog:
            out.warn(f"{view['name']} is a catalog entry: `pai edh run {view['workload']}` adds typed settings, "
                     "presets, the run record and --watch")
        env = parse_env(env_pairs, definition, out, entry=entry)
        check_checkpoint_prefix(env, definition)

        if gpus is not None:
            if gpus < 1:
                raise BatchFailure(EXIT_USAGE, "--gpus must be at least 1")
            if not view["gpus"]:
                raise BatchFailure(EXIT_USAGE, f"{view['name']} requests no GPU; --gpus does not apply")
            if gpus > view["gpus"]:
                raise BatchFailure(EXIT_USAGE, f"--gpus {gpus} exceeds the {view['gpus']} GPU(s) {view['name']} is "
                                               "sized for: the job would never fit the compute environment")

        argv = None
        if command_text is not None and is_catalog and not (entry is not None and entry.allows_command_override):
            why = ("the catalog lock is not readable here, so its command policy cannot be checked" if entry is None
                   else f"the catalog entry {entry.id} does not allow command overrides")
            raise BatchFailure(EXIT_USAGE, f"--command is refused for {view['name']}: {why}",
                               hint=f"Use the entry's settings instead: pai edh run {view['workload']} --help")
        if command_text is not None:
            try:
                argv = shlex.split(command_text)
            except ValueError as exc:
                raise BatchFailure(EXIT_USAGE, f"--command: {exc}") from None
            if not argv:
                raise BatchFailure(EXIT_USAGE, "--command is empty")
            default_command = (definition.get("containerProperties") or {}).get("command") or []
            if default_command[:1] == ["batch-train"] and argv[:1] != ["batch-train"]:
                out.warn("this image starts training only with the command batch-train; your command replaces it")
            out.warn("--command replaces the definition's command and runs with the definition's job role")

        if array_size is not None:
            if not 2 <= array_size <= 10000:
                raise BatchFailure(EXIT_USAGE, "--array-size must be between 2 and 10000")
            out.warn(f"array job: {array_size} children run the same settings unless the command reads "
                     "AWS_BATCH_JOB_ARRAY_INDEX")

        dependencies = []
        for dep in depends_on:
            if not _JOB_ID.match(dep):
                raise BatchFailure(EXIT_USAGE, f"--depends-on {dep!r} is not an AWS Batch job id (a UUID)")
            if dep not in dependencies:
                dependencies.append(dep)
        if len(dependencies) > MAX_DEPENDENCIES:
            raise BatchFailure(EXIT_USAGE, f"--depends-on accepts at most {MAX_DEPENDENCIES} jobs")

        if job_name is not None and not _JOB_NAME.match(job_name):
            raise BatchFailure(EXIT_USAGE, "--name must start with a letter or digit and use only letters, "
                                           "digits, '-' and '_' (at most 128 characters)")
        name = job_name or default_job_name(view["name"], _user(settings, client))

        region = _arn_region(definition.get("jobDefinitionArn")) or getattr(settings, "region", None)
        price = None
        if view["instance_type"] and region:
            usd = hourly_price_usd(view["instance_type"], region, settings, client=client)
            if usd is not None:
                children = array_size or 1
                price = dict(output.money(usd), instance_type=view["instance_type"],
                             max_amount=round(usd * timeout / 3600 * children, 2))
            else:
                out.warn(pricing.unknown_warning(view["instance_type"]))

        queue_name = target.get("jobQueueName")
        out.info(f"Definition  {view['name']}:{view['revision']}  ({view['gpus'] or 0} GPU, "
                 f"{view['instance_type'] or 'instance type unknown'})")
        out.info(f"Queue       {queue_name}")
        out.info(f"Job name    {name}")
        out.info(f"Timeout     {_human_duration(timeout)} per attempt")
        if env:
            out.info(f"Environment {', '.join(item['name'] for item in env)}")
        if argv:
            out.info(f"Command     {' '.join(shlex.quote(a) for a in argv)}")
        if array_size:
            out.info(f"Array       {array_size} children")
        if dependencies:
            out.info(f"Depends on  {', '.join(dependencies)}")
        if price:
            out.info(f"Cost        about ${price['amount']:.2f}/h On-Demand per job; at most about "
                     f"${price['max_amount']:.2f} if it runs to the timeout")
        _confirm(out, yes, "Submit this job?")

        form = {
            "job_name": name,
            "job_definition": definition["jobDefinitionArn"],
            "job_queue": queue_name,
            "execution_timeout": str(timeout),
        }
        if env:
            form["envVars"] = json.dumps(env)
        if gpus is not None:
            form["consumableResources"] = json.dumps([{"type": "GPU", "value": str(gpus)}])
        if argv:
            form["overrideCommands"] = json.dumps(argv)
        if array_size:
            form["array_size"] = str(array_size)
        if dependencies:
            form["job_dependencies"] = ",".join(dependencies)
        job_id = post_job(client, form, out, queue=queue_name)

        data = {
            "job_id": job_id,
            "name": name,
            "queue": queue_name,
            "definition": f"{view['name']}:{view['revision']}",
            "timeout_seconds": timeout,
            "owner": _user(settings, client),
            "gpus": gpus if gpus is not None else view["gpus"],
            "env_keys": [item["name"] for item in env],
            "command_override": argv is not None,
            "array_size": array_size,
            "depends_on": dependencies,
            "price": price,
            "next_steps": [f"pai edh batch show {job_id}", f"pai edh batch logs {job_id} --follow"],
        }

        def human(d):
            click.echo(d["job_id"])
            out.info(f"Submitted {d['name']}. Follow it with: pai edh batch logs {d['job_id']} --follow")

        return data, human

    _run(ctx, "batch.submit", as_json, body)


def _jobs_table(views: list[dict]) -> None:
    _table([dict(v, duration=_human_duration(v["duration_seconds"])) for v in views],
           [("id", "ID"), ("name", "NAME"), ("status", "STATUS"), ("queue", "QUEUE"),
            ("definition", "DEFINITION"), ("created_at", "CREATED"), ("duration", "DURATION")])


@click.command("list")
@click.option("--since", "since_text", default="48h", show_default=True, metavar="DURATION",
              help="Jobs created within this window (EDH filters by creation time; at most 30d).")
@click.option("--status", type=click.Choice(STATUSES, case_sensitive=False), help="Only jobs in this status.")
@click.option("--queue", metavar="NAME", help="Only jobs of this queue (also lists a DISABLED queue).")
@click.option("--watch", is_flag=True, help="Repeat at least every 60 s until interrupted (JSON Lines with --json).")
@click.option("--interval", default=MIN_WATCH_SECONDS, show_default=True, type=int,
              help="Seconds between --watch polls (minimum 60).")
@_json_option
@click.pass_context
def list_cmd(ctx, since_text, status, queue, watch, interval, as_json):
    """List your own jobs, newest first."""
    status = status.upper() if status else None

    def body(out, settings, client):
        since = _since(since_text)
        if not watch:
            views = [job_view(j) for j in own_jobs(client, since, status, queue)]
            if not views:
                out.info(f"No jobs created in the last {_human_duration(since)}.")
            return {"jobs": views, "since_seconds": since}, (lambda d: _jobs_table(d["jobs"]))
        pause = max(MIN_WATCH_SECONDS, interval or MIN_WATCH_SECONDS)
        try:
            while True:
                views = [job_view(j) for j in own_jobs(client, since, status, queue)]
                if out.as_json:
                    out.emit_line({"jobs": views, "since_seconds": since})
                else:
                    click.echo(f"--- {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
                    _jobs_table(views)
                time.sleep(pause)
        except KeyboardInterrupt:
            raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled") from None

    _run(ctx, "batch.list", as_json, body)


batch.add_command(list_cmd, "list")
# `jobs` is an alias of `list`: a hidden shallow copy, so `pai edh batch --help` lists the command once.
_jobs_alias = click.Command("jobs", params=list_cmd.params, callback=list_cmd.callback, help=list_cmd.help,
                            hidden=True)
batch.add_command(_jobs_alias, "jobs")


@batch.command("show")
@click.argument("job_id")
@click.option("--since", "since_text", default="72h", show_default=True, metavar="DURATION",
              help="Search jobs created within this window.")
@click.option("--queue", metavar="NAME", help="Search this queue (needed for a DISABLED queue).")
@_json_option
@click.pass_context
def show_cmd(ctx, job_id, since_text, queue, as_json):
    """Show one of your jobs."""

    def body(out, settings, client):
        view = job_view(_find_job(client, settings, job_id, _since(since_text), queue))

        def human(v):
            for key in ("id", "name", "status", "status_reason", "queue", "definition", "owner", "created_at",
                        "started_at", "stopped_at"):
                if v.get(key) is not None:
                    click.echo(f"{key.replace('_', ' '):<14}{v[key]}")
            if v["duration_seconds"] is not None:
                click.echo(f"{'duration':<14}{_human_duration(v['duration_seconds'])}")
            if v["timeout_seconds"]:
                click.echo(f"{'timeout':<14}{_human_duration(v['timeout_seconds'])}")
            for i, attempt in enumerate(v["attempts"], 1):
                click.echo(f"{'attempt ' + str(i):<14}exit {attempt['exit_code']} {attempt['reason'] or ''}".rstrip())
            if v["log_stream"]:
                click.echo(f"{'log':<14}{v['log_group']} {v['log_stream']}")
            if v["env_keys"]:
                click.echo(f"{'environment':<14}{', '.join(v['env_keys'])}")

        return view, human

    _run(ctx, "batch.show", as_json, body)


@batch.command("cancel")
@click.argument("job_id")
@click.option("--since", "since_text", default="72h", show_default=True, metavar="DURATION",
              help="Search jobs created within this window.")
@click.option("--queue", metavar="NAME", help="Search this queue (needed for a DISABLED queue).")
@click.option("--reason", default=None, help="Reason recorded on the job.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def cancel_cmd(ctx, job_id, since_text, queue, reason, yes, as_json):
    """Cancel (terminate) one of your jobs."""

    def body(out, settings, client):
        # Only a job found in the caller's own listing is ever cancelled: EDH lists only the caller's jobs and
        # checks the owner again when it terminates.
        job = _find_job(client, settings, job_id, _since(since_text), queue)
        previous = job.get("status")
        data = {"job_id": job_id, "name": job.get("jobName"), "previous_status": previous, "cancelled": False}
        if previous in TERMINAL:
            out.info(f"Job {job_id} already {previous.lower()}; nothing to cancel.")
            return data, None
        text = cancel_reason(reason, _user(settings, client))
        out.info(f"Job {job_id} ({job.get('jobName')}) is {previous}.")
        _confirm(out, yes, "Cancel this job?")
        cancel_job(client, job_id, text)
        data["cancelled"] = True

        def human(d):
            out.info(f"Cancelled {d['job_id']}.")

        return data, human

    _run(ctx, "batch.cancel", as_json, body)


def _portal_base(settings, client) -> str | None:
    """The EDH portal URL: the configured endpoint, else the one remembered with the token at login."""
    endpoint = getattr(settings, "endpoint", None)
    if not endpoint:
        try:
            endpoint = getattr(client.store.find(), "endpoint", None)
        except Exception:  # noqa: BLE001 - only used for a hint
            endpoint = None
    return endpoint.rstrip("/") if endpoint else None


def _portal_steps(settings, client, view: dict, console_url: str) -> list[str]:
    endpoint = _portal_base(settings, client)
    portal = f"{endpoint}/containers/batch/list" if endpoint else "the EDH portal"
    steps = [
        f"In the EDH portal open {portal} (AWS Batch Containers > My Batch Jobs), widen the time range if needed, "
        "and choose Info on the job: it shows the status, exit code and log stream name.",
        f"Open the log stream in the CloudWatch console (needs AWS console access): {console_url}" if console_url
        else "Open the log stream in the CloudWatch console of the job's Region (needs AWS console access).",
        "Or run this command again with AWS credentials that allow logs:GetLogEvents on "
        f"{view['log_group'] or DEFAULT_LOG_GROUP} (for example set AWS_PROFILE, or edh.awsProfile in config.json).",
    ]
    return steps


@batch.command("logs")
@click.argument("job_id")
@click.option("--follow", is_flag=True, help="Keep printing new lines until the job ends.")
@click.option("--print-link", is_flag=True, help="Only print where to view the logs.")
@click.option("--since", "since_text", default="72h", show_default=True, metavar="DURATION",
              help="Search jobs created within this window.")
@click.option("--queue", metavar="NAME", help="Search this queue (needed for a DISABLED queue).")
@_json_option
@click.pass_context
def logs_cmd(ctx, job_id, follow, print_link, since_text, queue, as_json):
    """Print a job's logs (CloudWatch Logs with your AWS credentials), or where to view them."""

    def body(out, settings, client):
        since = _since(since_text)
        raw = _find_job(client, settings, job_id, since, queue)
        view = job_view(raw)
        region = view["region"] or getattr(settings, "region", None)  # the job ARN carries it; never guessed
        group = view["log_group"] or _batch_setting(settings, "log_group") or DEFAULT_LOG_GROUP
        console_url = _console_url(region, group, view["log_stream"]) if region else None
        data = {"job_id": job_id, "status": view["status"], "log_group": group, "log_stream": view["log_stream"],
                "console_url": console_url, "events": [], "aws_credentials": False}

        session = None if print_link or not region else aws_session(settings, region)
        if session is None:
            if not print_link:
                out.warn("no AWS credentials found, so the CLI cannot read CloudWatch Logs")
            data["how_to_view"] = _portal_steps(settings, client, view, console_url)

            def human(d):
                if d["log_stream"]:
                    click.echo(f"Log group   {d['log_group']}\nLog stream  {d['log_stream']}")
                else:
                    click.echo(f"The job has no log stream yet (status {d['status']}); it appears when the "
                               "container starts.")
                for i, step in enumerate(d["how_to_view"], 1):
                    click.echo(f"{i}. {step}")

            return data, human

        data["aws_credentials"] = True
        logs = session.client("logs", region_name=region)
        stream = view["log_stream"]
        status = view["status"]
        token = None
        last_status_check = time.monotonic()
        try:
            while True:
                if stream:
                    try:
                        events, token = _read_events(logs, group, stream, token)
                    except BatchFailure as failure:
                        if failure.exit_code == EXIT_AUTH:
                            steps = _portal_steps(settings, client, view, data["console_url"])
                            failure.hint = f"{failure.hint} Without it: {steps[0]}"
                        raise
                    for event in events:
                        record = {"timestamp": _iso(event.get("timestamp")), "message": event.get("message", "")}
                        if follow and out.as_json:
                            out.emit_line({"job_id": job_id, "event": record})
                        elif out.as_json:
                            data["events"].append(record)
                        else:
                            click.echo(_scrub(record["message"].rstrip("\n")))
                    if not follow:
                        break
                    if not events and status in TERMINAL:
                        break
                elif not follow:
                    out.info(f"The job has no log stream yet (status {status}); it appears when the container "
                             "starts. Use --follow to wait for it.")
                    break
                elif status in TERMINAL:
                    out.info(f"The job ended ({status}) without a log stream.")
                    break
                time.sleep(LOG_POLL_SECONDS)
                if time.monotonic() - last_status_check >= MIN_WATCH_SECONDS:
                    last_status_check = time.monotonic()
                    raw = _find_job(client, settings, job_id, since, queue)
                    fresh = job_view(raw)
                    status, stream = fresh["status"], stream or fresh["log_stream"]
                    if stream and not data["log_stream"]:
                        data["log_stream"] = stream
                        data["console_url"] = _console_url(region, group, stream)
        except KeyboardInterrupt:
            raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled") from None
        data["status"] = status
        if follow:
            out.streamed = True
            if status == "FAILED":
                raise BatchFailure(EXIT_RUN_FAILED, f"job {job_id} failed", kind=failure_kind(raw), data=data,
                                   hint=f"Details: pai edh batch show {job_id}")
        return data, None

    _run(ctx, "batch.logs", as_json, body)


def _tail_events(logs, group: str, stream: str, limit: int):
    """The last ``limit`` events of a stream; AWS errors become BatchFailures like ``_read_events``."""
    try:
        reply = logs.get_log_events(logGroupName=group, logStreamName=stream, startFromHead=False, limit=limit)
    except Exception as exc:  # noqa: BLE001
        _raise_logs_error(exc, group, stream)
    return reply.get("events") or []


def _raise_logs_error(exc, group: str, stream: str):
    try:
        code = str(exc.response["Error"]["Code"])  # botocore ClientError
    except (AttributeError, KeyError, TypeError):
        code = ""
    if code in ("AccessDeniedException", "AccessDenied", "UnrecognizedClientException", "ExpiredTokenException"):
        raise BatchFailure(EXIT_AUTH, f"CloudWatch Logs refused the read ({code})",
                           hint=f"Your AWS identity needs logs:GetLogEvents on {group}.") from None
    if code == "ResourceNotFoundException":
        raise BatchFailure(EXIT_NOT_FOUND, f"log stream {stream} not found in {group}") from None
    if code:
        raise BatchFailure(EXIT_EDH, f"CloudWatch Logs error {code}") from None
    raise BatchFailure(EXIT_TRANSPORT, f"cannot read CloudWatch Logs ({type(exc).__name__})") from None


def _read_events(logs, group: str, stream: str, token):
    """All new events of a stream from ``token`` on; AWS errors become BatchFailures."""
    events = []
    try:
        while True:
            kwargs = {"logGroupName": group, "logStreamName": stream, "startFromHead": True}
            if token:
                kwargs["nextToken"] = token
            reply = logs.get_log_events(**kwargs)
            batch_events = reply.get("events") or []
            events.extend(batch_events)
            next_token = reply.get("nextForwardToken")
            if not batch_events or next_token == token:
                return events, next_token or token
            token = next_token
    except Exception as exc:  # noqa: BLE001
        _raise_logs_error(exc, group, stream)


def register(group: click.Group) -> None:
    """Add ``batch`` to the ``pai edh`` group."""
    group.add_command(batch)
