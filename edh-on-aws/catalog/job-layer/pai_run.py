#!/usr/bin/env python3
"""pai-run: the PAI run contract for training-job catalog entries (AWS Batch, Amazon EKS and local runs).

The job layer (``pai edh admin catalog images``) installs this file as ``/usr/local/lib/pai/pai_run.py`` and
makes the POSIX ``sh`` shim ``/usr/local/lib/pai/pai-run`` the image ENTRYPOINT. The shim starts this program in
the first Python that works, always isolated (``python -I``), and only when ``PAI_RUN_CONTRACT`` is set; without
it the image's original ENTRYPOINT runs unchanged. README.md next to this file describes the whole contract.

For every run, on every launch path (CLI, EDH portal, pipelines, local), it:

1. derives the run id and the owner (AWS Batch ``DescribeJobs`` on its own job, the values that the EKS admission
   policy injects, or the local user);
2. renders the output variables for ``s3://<bucket>/<base>/<run id>/`` and exports them to the workload;
3. writes ``run.json`` with a conditional put. A run id that another job already holds stops the run before the
   workload starts (exit 64), so outputs are never overwritten through the contract;
4. prints ``PAI_RUN <run id> ...`` as the first log line;
5. starts the workload (the original ENTRYPOINT, or the contract's entrypoint, plus the arguments), passes its
   output through with credentials redacted, and keeps a redacted copy;
6. uploads that copy as append-only log parts, writes a heartbeat every minute and, when the entry asks for it,
   copies the declared output folders to ``partial/`` while the workload runs;
7. stops the workload at a soft deadline before the hard timeout, uploads the declared output folders to
   ``partial/`` and exits 124;
8. after a non-zero exit uploads the declared output folders to ``partial/``. At every end it writes the final
   log part, the output manifest, the metrics, ``status.json`` and the index record, and exits with the
   workload's exit code.

It never changes the workload's exit code except for its deliberate refusals (64) and the soft deadline (124),
and it never blocks a run because of its own failure: without an S3 client, without access to the records, or
after an internal error before the start, the workload still runs ("degraded").

Standard library only; Python 3.8 or later. It never reads a secret and never prints a credential: AWS access
comes from the default credential chain (the job role, EKS Pod Identity, or a local profile).
"""

from __future__ import annotations

import atexit
import calendar
import json
import os
import random
import re
import select
import shutil
import signal
import socket
import stat as statmod
import subprocess
import sys
import tempfile
import threading
import time

VERSION = "1"
CONTRACT_VERSION = 1
ENTRYPOINT_FILE = "/etc/pai/entrypoint.json"
RECORDS_LAYOUT = "v1"              # the records' layout version: <location>/v1/runs/...

RUN_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,49}[a-z0-9])?$")
ENTRY_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SETTING_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
KEY_PART_RE = re.compile(r"^[A-Za-z0-9!_.*'()-]+(?:/[A-Za-z0-9!_.*'()-]+)*$")
PLACEHOLDER_RE = re.compile(r"\{([a-z]+(?:\.[a-z_]+)?)\}")
TEMPLATE_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
CATALOG_RE = re.compile(r"^v1/(\d{1,6})/([0-9a-f]{12})$")
ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|\+00:00)$")

EXIT_REFUSED = 64
EXIT_SOFT_DEADLINE = 124
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127

PORTAL_EMPTY_TIMEOUT = 86400     # what EDH sends to AWS Batch when the portal's Execution timeout is left empty
HEARTBEAT_SECONDS = 60
LOG_SYNC_SECONDS = {"batch": 300, "eks": 60, "local": 60}
PART_BYTES = 8 * 1024 * 1024     # a log part is uploaded at this size, or every log_sync_seconds
LOG_CAP_BYTES = 2 * 1024 ** 3    # per run; beyond it one rotating part keeps the newest output
BUFFER_LIMIT_BYTES = 64 * 1024 * 1024
LINE_LIMIT_BYTES = 64 * 1024
PLATFORM_SIGNAL_WAIT = 20.0      # after a platform SIGTERM; ECS sends SIGKILL about 30 s after it
SOFT_KILL_WAIT_MAX = 120.0
END_RESERVE_SECONDS = 15.0       # kept free for the final log part and the status
DRAIN_SECONDS = 10.0
MANIFEST_LIMIT = 1000
RESULT_LIMIT = 300
LAST_LINE_LIMIT = 500
SETTING_LIMIT = 2048
METRICS_FILE_LIMIT = 1024 * 1024
RECORD_READ_LIMIT = 1024 * 1024


# ----------------------------------------------------------------------------------------------- small helpers

def utc_iso(ts=None):
    """``2026-12-18T09:00:00Z`` for a POSIX time (now when None)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if ts is None else ts))


def parse_iso(text):
    """POSIX time of ``YYYY-MM-DDTHH:MM:SS[.fff](Z|+00:00)``, else None (Python 3.8 has no ``Z`` parsing)."""
    match = ISO_RE.match(str(text or "").strip())
    if not match:
        return None
    try:
        return float(calendar.timegm(tuple(int(g) for g in match.groups()) + (0, 0, 0)))
    except (ValueError, OverflowError):
        return None


def positive_int(value):
    """An integer > 0 from an int or a decimal string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value or "").strip()
    if re.match(r"^\d{1,9}$", text):
        number = int(text)
        return number if number > 0 else None
    return None


def signal_name(number):
    try:
        return signal.Signals(number).name
    except (ValueError, AttributeError):
        return "signal %d" % number


def exit_code_of(returncode):
    """The shell's exit code of a finished child: its own code, or 128 + N when signal N ended it."""
    if returncode is None:
        return 1
    return returncode if returncode >= 0 else 128 - returncode


# ----------------------------------------------------------------------------------------------- redaction

REDACTED = "[REDACTED]"
# One cheap search per line decides whether the full rules run at all.
_TRIGGER = re.compile(r"(?i)edh_|hf_|gh[pousr]_|github_pat_|AKIA|ASIA|-----BEGIN|authoriz|x-edh-|bearer|token"
                      r"|secret|passw|api.?key|access.?key|private.?key|credential")
_SECRET_KEY = (r"[A-Za-z0-9_.-]*?(?:token|secret|passw(?:or)?d|api[_-]?key|access[_-]?key|private[_-]?key"
               r"|credentials?)")
_RULES = (
    (re.compile(r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{40,}"), "edh_" + REDACTED),
    (re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}"), "hf_" + REDACTED),
    (re.compile(r"(?<![A-Za-z0-9])(gh[pousr]_)[A-Za-z0-9]{30,}"), "\\1" + REDACTED),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), "github_pat_" + REDACTED),
    (re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"), REDACTED),
    (re.compile(r"(?i)((?:proxy-)?authorization[\"']?\s*[:=]\s*)\S.*"), "\\1" + REDACTED),
    (re.compile(r"(?i)(x-edh-[a-z-]*(?:token|password)[\"']?\s*[:=]\s*)\S.*"), "\\1" + REDACTED),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{16,}"), "\\1" + REDACTED),
    (re.compile(r"(?i)(?<![A-Za-z0-9_:/])(" + _SECRET_KEY + r"[\"']?\s*[:=]\s*)([\"'])(?!\[REDACTED\])(.*?)(?<!\\)\2"),
     "\\1\\2" + REDACTED + "\\2"),
    # A value that an earlier rule already redacted in part (hf_[REDACTED]) is consumed whole.
    (re.compile(r"(?i)(?<![A-Za-z0-9_:/])(" + _SECRET_KEY + r"[\"']?\s*[:=]\s*)(?![\"'])(?!\[REDACTED\](?![\w\[]))"
                r"(?:[A-Za-z0-9_]*\[REDACTED\]|[^\s\"',;&}\]\[])+"), "\\1" + REDACTED),
)
_PEM_LINE = re.compile(r"-----BEGIN [A-Z0-9 ]{1,64}-----.*?-----END [A-Z0-9 ]{1,64}-----")
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{1,64}-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{1,64}-----")
_PEM_MAX_LINES = 400


def redact_text(text):
    """Credentials removed from one line of text: EDH, Hugging Face and GitHub tokens, AWS access key ids,
    Authorization and EDH token headers, bearer tokens, and the values of secret-like keys."""
    if not text or not _TRIGGER.search(text):
        return text
    if "-----BEGIN" in text:
        text = _PEM_LINE.sub(REDACTED, text)
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


class LineRedactor:
    """Per-stream redaction that also removes multi-line PEM blocks (BEGIN ... END)."""

    def __init__(self):
        self.in_pem = 0

    def __call__(self, line):
        if self.in_pem:
            self.in_pem += 1
            if _PEM_END.search(line) or self.in_pem > _PEM_MAX_LINES:
                self.in_pem = 0
            return REDACTED
        if "-----BEGIN" in line:
            line = _PEM_LINE.sub(REDACTED, line)
            begin = _PEM_BEGIN.search(line)
            if begin:
                self.in_pem = 1
                return redact_text(line[:begin.start()]) + REDACTED
        return redact_text(line)


# ----------------------------------------------------------------------------------------------- templates

def render_template(template, values):
    """``{name}`` replaced from ``values``; None when a name is missing (no format specs, no attribute access)."""
    missing = []

    def substitute(match):
        name = match.group(1)
        if name not in values or values[name] is None:
            missing.append(name)
            return ""
        return str(values[name])

    out = TEMPLATE_RE.sub(substitute, str(template))
    return None if missing else out


def render_outputs(outputs, run_id):
    """The workload's output variables, the run prefix and the run URI (``{outputs.bucket}``, ``{outputs.prefix}``,
    ``{outputs.uri}`` and ``{run.id}``). Without a usable outputs bucket (local runs, or a deploy-time placeholder that
    was never filled in) no variable is set."""
    bucket = str(outputs.get("bucket") or "")
    base = str(outputs.get("base") or "").strip("/")
    prefix = (base + "/" + run_id) if base else run_id
    if not BUCKET_RE.match(bucket):
        return {}, prefix, None
    uri = "s3://%s/%s" % (bucket, prefix)
    values = {"outputs.bucket": bucket, "outputs.prefix": prefix, "outputs.uri": uri, "run.id": run_id}
    rendered = {}
    for name, template in sorted((outputs.get("env") or {}).items()):
        if not ENV_NAME_RE.match(str(name)):
            continue
        rendered[str(name)] = PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), str(template))
    return rendered, prefix, uri


# ----------------------------------------------------------------------------------------------- identity and time

class Refusal(Exception):
    """A deliberate refusal before the workload starts (exit 64). ``line`` is printed as it is."""

    def __init__(self, line):
        Exception.__init__(self, line)
        self.line = line


def detect_backend(environ):
    backend = str(environ.get("PAI_BACKEND") or "").strip().lower()
    if backend in ("batch", "eks", "local"):
        return backend
    if environ.get("AWS_BATCH_JOB_ID"):
        return "batch"
    if environ.get("PAI_EDH_JOB") or environ.get("KUBERNETES_SERVICE_HOST"):
        return "eks"
    return "local"


def derive_run_id(entry, environ, backend, now=None, rand=None):
    """``(run id, how)``: ``PAI_RUN_ID``; on EKS ``PAI_EDH_JOB``; on AWS Batch portal runs
    ``<entry>-j<first 12 hex of the job id>`` (stable across retry attempts); otherwise a new local id."""
    if environ.get("AWS_BATCH_JOB_ARRAY_INDEX") not in (None, ""):
        raise Refusal("PAI_RUN_REFUSED array jobs are not supported for catalog entries; leave Array size empty")
    claimed = str(environ.get("PAI_RUN_ID") or "").strip()
    if claimed:
        if not RUN_ID_RE.match(claimed):
            raise Refusal("PAI_RUN_REFUSED PAI_RUN_ID %r is not a valid run id (lower-case letters, digits and '-', "
                          "at most 51 characters); nothing ran" % claimed[:80])
        return claimed, "PAI_RUN_ID"
    if backend == "eks":
        job = str(environ.get("PAI_EDH_JOB") or "").strip()
        if job:
            if not RUN_ID_RE.match(job):
                raise Refusal("PAI_RUN_REFUSED the job name %r is not a valid run id (lower-case letters, digits "
                              "and '-', at most 51 characters); nothing ran" % job[:80])
            return job, "PAI_EDH_JOB"
    job_id = str(environ.get("AWS_BATCH_JOB_ID") or "").split(":", 1)[0]
    hexes = re.sub(r"[^0-9a-f]", "", job_id.lower())
    if backend == "batch" and len(hexes) >= 12:
        return "%s-j%s" % (entry, hexes[:12]), "AWS_BATCH_JOB_ID"
    moment = time.gmtime(time.time() if now is None else now)
    suffix = "%04x" % ((rand or random.SystemRandom()).randrange(0x10000))
    return "%s-%s-%s" % (entry, time.strftime("%y%m%d-%H%M%S", moment), suffix), "generated"


def attempt_label(environ, backend):
    """``AWS_BATCH_JOB_ATTEMPT`` on Batch, the pod name's suffix on EKS, else ``1``."""
    if backend == "batch":
        value = str(environ.get("AWS_BATCH_JOB_ATTEMPT") or "1").strip()
        return value if re.match(r"^\d{1,4}$", value) else "1"
    if backend == "eks":
        name = str(environ.get("HOSTNAME") or socket.gethostname() or "")
        suffix = name.rsplit("-", 1)[-1].lower()
        return suffix if re.match(r"^[a-z0-9]{1,16}$", suffix) else "1"
    return "1"


def budget_seconds(contract, environ, backend, job_timeout=None):
    """``(T, source)``: the run's time budget in seconds, never above the entry's cap ``max_runtime_s``.

    ``PAI_EDH_TIMEOUT_SECONDS`` when set (the CLI always sets it), capped on Batch by the job's own attempt
    timeout. Otherwise the job's attempt timeout, unless it is exactly 86400, which is what EDH sends for an empty
    Execution timeout; then, or when the attempt timeout is unknown, the portal preset's ``default_runtime_s``.
    """
    cap = positive_int(contract.get("max_runtime_s"))
    default = positive_int(contract.get("default_runtime_s"))
    explicit = positive_int(environ.get("PAI_EDH_TIMEOUT_SECONDS"))
    job_timeout = positive_int(job_timeout) if backend == "batch" else None
    if explicit:
        budget, source = explicit, "PAI_EDH_TIMEOUT_SECONDS"
        if job_timeout and job_timeout < budget:
            budget, source = job_timeout, "execution-timeout"
    elif job_timeout and job_timeout != PORTAL_EMPTY_TIMEOUT:
        budget, source = job_timeout, "execution-timeout"
    elif default:
        budget, source = default, "default-runtime"
    elif cap:
        budget, source = cap, "max-runtime"
    else:
        return None, "none"
    if cap and budget > cap:
        budget, source = cap, "max-runtime"
    return budget, source


def upload_grace(contract, budget):
    """Seconds before the hard deadline at which the workload is stopped: the entry's ``upload_grace_seconds``, else
    min(10 min, 10 % of the budget) but at least 2 min; never more than half the budget."""
    grace = positive_int(contract.get("upload_grace_seconds"))
    if grace is None:
        grace = max(120, min(600, budget // 10))
    return max(1, min(grace, budget // 2)) if budget >= 2 else 0


def hard_deadline_wall(backend, budget, start_wall, first_start_wall=None, submitted_wall=None, startup_s=None):
    """When the budget ends (POSIX time). EKS: the earlier of the first pod's start + T and, for CLI runs, the
    submit time + T + the start-up allowance, because the Job deadline counts from its creation and covers every
    pod. Batch and local: this attempt's start + T (each Batch attempt gets a fresh timeout)."""
    if not budget:
        return None
    if backend != "eks":
        return start_wall + budget
    candidates = [(first_start_wall or start_wall) + budget]
    allowance = positive_int(startup_s)
    if submitted_wall is not None and allowance:
        candidates.append(submitted_wall + budget + allowance)
    return min(candidates)


# ----------------------------------------------------------------------------------------------- storage

class StoreError(Exception):
    """A storage call failed. ``code`` is the S3 error code (``PreconditionFailed``, ``ConditionalRequestConflict``,
    ``AccessDenied``, ``NoSuchKey``, ``NoCredentials``, ``Unsupported``, ...)."""

    def __init__(self, code, message="", status=None):
        Exception.__init__(self, message or code)
        self.code = str(code or "Error")
        self.status = status

    @property
    def denied(self):
        return self.code in ("AccessDenied", "AccessDeniedException", "Forbidden", "403", "NoCredentials",
                             "InvalidAccessKeyId", "ExpiredToken", "AllAccessDisabled", "InvalidToken")

    @property
    def precondition(self):
        return self.code in ("PreconditionFailed", "412") or self.status == 412

    @property
    def conflict(self):
        return self.code in ("ConditionalRequestConflict", "409") or self.status == 409

    @property
    def missing(self):
        return self.code in ("NoSuchKey", "404", "NotFound") or self.status == 404


class FileStore:
    """Records in a local folder (``file://`` records: local runs). Keys are relative paths below the root."""

    name = "file"
    version = VERSION

    def __init__(self, root):
        self.root = root

    def _path(self, key):
        parts = [part for part in str(key).split("/") if part]
        if not parts or any(part in (".", "..") for part in parts):
            raise StoreError("InvalidKey", "invalid key")
        return os.path.join(self.root, *parts)

    def conditional_supported(self):
        return True

    def put_bytes(self, bucket, key, data, content_type="application/json", if_none_match=False):
        path = self._path(key)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if if_none_match:
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                except FileExistsError:
                    raise StoreError("PreconditionFailed", "the object exists", 412) from None
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                return
            temporary = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
            with open(temporary, "wb") as handle:
                handle.write(data)
            os.replace(temporary, path)
        except PermissionError:
            raise StoreError("AccessDenied", "permission denied", 403) from None
        except OSError as exc:
            if isinstance(exc, StoreError):
                raise
            raise StoreError("Error", str(exc)) from None

    def get_bytes(self, bucket, key, limit=RECORD_READ_LIMIT):
        try:
            with open(self._path(key), "rb") as handle:
                return handle.read(limit)
        except FileNotFoundError:
            raise StoreError("NoSuchKey", "no such key", 404) from None
        except PermissionError:
            raise StoreError("AccessDenied", "permission denied", 403) from None

    def put_file(self, bucket, key, path, timeout=None):
        dest = self._path(key)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            temporary = "%s.tmp-%d-%d" % (dest, os.getpid(), threading.get_ident())
            shutil.copyfile(path, temporary)
            os.replace(temporary, dest)
        except PermissionError:
            raise StoreError("AccessDenied", "permission denied", 403) from None
        except OSError as exc:
            raise StoreError("Error", str(exc)) from None

    def list(self, bucket, prefix, limit=MANIFEST_LIMIT):
        base = self._path(prefix)
        found = []
        for folder, dirs, files in os.walk(base):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(folder, name)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                found.append((os.path.relpath(path, self.root).replace(os.sep, "/"), size))
                if len(found) > limit:
                    return found[:limit], True
        return found, False


class Boto3Store:
    """Amazon S3 through boto3 (the wrapper's own interpreter must have it)."""

    name = "boto3"

    def __init__(self, boto3_module):
        self.version = str(getattr(boto3_module, "__version__", "") or "?")
        self._boto3 = boto3_module
        config = None
        try:
            from botocore.config import Config

            config = Config(retries={"max_attempts": 4, "mode": "standard"}, connect_timeout=10, read_timeout=120)
        except Exception:  # noqa: BLE001 - an old botocore only loses the tuning
            config = None
        self._s3 = boto3_module.client("s3", config=config) if config is not None else boto3_module.client("s3")

    @staticmethod
    def _error(exc):
        response = getattr(exc, "response", None) or {}
        code = str((response.get("Error") or {}).get("Code") or "")
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        name = type(exc).__name__
        text = str(exc)
        if not code:
            if name in ("NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError"):
                code = "NoCredentials"
            elif name == "ParamValidationError":
                code = "Unsupported"
            else:
                found = re.search(r"An error occurred \(([^)]+)\)", text)
                code = found.group(1) if found else name
        return StoreError(code, text[:300], status)

    def conditional_supported(self):
        try:
            members = self._s3.meta.service_model.operation_model("PutObject").input_shape.members
            return "IfNoneMatch" in members
        except Exception:  # noqa: BLE001
            return False

    def put_bytes(self, bucket, key, data, content_type="application/json", if_none_match=False):
        kwargs = {"Bucket": bucket, "Key": key, "Body": data, "ContentType": content_type}
        if if_none_match:
            kwargs["IfNoneMatch"] = "*"
        try:
            self._s3.put_object(**kwargs)
        except Exception as exc:  # noqa: BLE001 - botocore's exceptions are classified by their code
            raise self._error(exc) from None

    def get_bytes(self, bucket, key, limit=RECORD_READ_LIMIT):
        try:
            return self._s3.get_object(Bucket=bucket, Key=key)["Body"].read(limit)
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from None

    def put_file(self, bucket, key, path, timeout=None):
        try:
            self._s3.upload_file(path, bucket, key)
        except Exception as exc:  # noqa: BLE001 - S3UploadFailedError carries the code in its text
            raise self._error(exc) from None

    def list(self, bucket, prefix, limit=MANIFEST_LIMIT):
        try:
            answer = self._s3.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=limit)
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from None
        items = [(str(o.get("Key")), int(o.get("Size") or 0)) for o in answer.get("Contents") or []]
        return items[:limit], bool(answer.get("IsTruncated"))

    def describe_job(self, job_id):
        try:
            jobs = self._boto3.client("batch").describe_jobs(jobs=[job_id]).get("jobs") or []
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from None
        return jobs[0] if jobs else None


_TEMP_DIRS = []


def _remove_temp_dirs():
    while _TEMP_DIRS:
        shutil.rmtree(_TEMP_DIRS.pop(), ignore_errors=True)


atexit.register(_remove_temp_dirs)


class AwsCliStore:
    """Amazon S3 through the AWS CLI on PATH, called with an argument list and never through a shell."""

    name = "awscli"

    def __init__(self, path, spawn):
        self.path = path
        self._spawn = spawn
        self._tmp = tempfile.mkdtemp(prefix="pai-run-")
        _TEMP_DIRS.append(self._tmp)  # the request bodies; removed before the wrapper exits
        self.version = "?"

    @staticmethod
    def _error(text, returncode):
        text = (text or "").strip()
        found = re.search(r"An error occurred \(([^)]+)\)", text)
        if found:
            code = found.group(1)
        elif "Unable to locate credentials" in text or "credentials" in text.lower() and "unable" in text.lower():
            code = "NoCredentials"
        elif re.search(r"Unknown options|unrecognized arguments|Unknown parameter|invalid choice", text):
            code = "Unsupported"
        elif returncode is None:
            code = "Timeout"
        else:
            code = "Error"
        code = {"412": "PreconditionFailed", "409": "ConditionalRequestConflict", "403": "AccessDenied",
                "404": "NoSuchKey"}.get(code, code)
        last = text.splitlines()[-1] if text else ""
        return StoreError(code, last[:300])

    def _call(self, args, timeout=120.0):
        environ = dict(os.environ)
        environ["AWS_PAGER"] = ""
        returncode, out, err = self._spawn([self.path] + list(args), environ, timeout)
        if returncode != 0:
            raise self._error(err or out, returncode)
        return out

    def conditional_supported(self):
        try:
            skeleton = json.loads(self._call(["s3api", "put-object", "--generate-cli-skeleton", "input"], 60.0))
        except (StoreError, ValueError):
            return False
        return isinstance(skeleton, dict) and "IfNoneMatch" in skeleton

    def cli_version(self):
        environ = dict(os.environ)
        environ["AWS_PAGER"] = ""
        returncode, out, err = self._spawn([self.path, "--version"], environ, 60.0)
        text = ((out or "") + " " + (err or "")).strip()
        found = re.search(r"aws-cli/(\S+)", text)
        self.version = found.group(1) if found else "?"
        return self.version

    def _body(self, data):
        fd, path = tempfile.mkstemp(dir=self._tmp)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    def put_bytes(self, bucket, key, data, content_type="application/json", if_none_match=False):
        body = self._body(data)
        try:
            args = ["s3api", "put-object", "--bucket", bucket, "--key", key, "--body", body,
                    "--content-type", content_type, "--output", "json"]
            if if_none_match:
                args += ["--if-none-match", "*"]
            self._call(args)
        finally:
            _remove(body)

    def get_bytes(self, bucket, key, limit=RECORD_READ_LIMIT):
        fd, path = tempfile.mkstemp(dir=self._tmp)
        os.close(fd)
        try:
            self._call(["s3api", "get-object", "--bucket", bucket, "--key", key, "--output", "json", path])
            with open(path, "rb") as handle:
                return handle.read(limit)
        finally:
            _remove(path)

    def put_file(self, bucket, key, path, timeout=None):
        self._call(["s3", "cp", path, "s3://%s/%s" % (bucket, key), "--only-show-errors", "--no-progress"],
                   timeout)

    def list(self, bucket, prefix, limit=MANIFEST_LIMIT):
        out = self._call(["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix,
                          "--max-items", str(limit), "--page-size", str(limit), "--output", "json"])
        try:
            answer = json.loads(out or "{}") or {}
        except ValueError:
            raise StoreError("Error", "unreadable listing") from None
        items = [(str(o.get("Key")), int(o.get("Size") or 0)) for o in answer.get("Contents") or []]
        return items[:limit], bool(answer.get("NextToken") or answer.get("IsTruncated"))

    def describe_job(self, job_id):
        out = self._call(["batch", "describe-jobs", "--jobs", job_id, "--output", "json"], 60.0)
        try:
            jobs = (json.loads(out or "{}") or {}).get("jobs") or []
        except ValueError:
            raise StoreError("Error", "unreadable DescribeJobs answer") from None
        return jobs[0] if jobs else None


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def parse_location(uri):
    """``("s3", bucket, prefix)`` or ``("file", folder, prefix)`` of a records location; None when it is not usable.

    The records always live in a folder named after the layout version, ``v1``: ``s3://<bucket>/v1`` and, for local
    runs, ``file://<folder>`` both hold ``.../v1/runs/...``. The folder is added when the location does not end in it.
    """
    text = str(uri or "").strip()
    if text.startswith("file://"):
        folder = text[len("file://"):].rstrip("/")
        if not folder.startswith("/") or "/../" in folder + "/":
            return None
        if folder.endswith("/" + RECORDS_LAYOUT):
            folder = folder[:-len(RECORDS_LAYOUT) - 1]
        return "file", folder or "/", RECORDS_LAYOUT
    match = re.match(r"^s3://([^/]+)/?(.*)$", text)
    if not match or not BUCKET_RE.match(match.group(1)):
        return None
    prefix = match.group(2).strip("/")
    if prefix and not KEY_PART_RE.match(prefix):
        return None
    if prefix.rsplit("/", 1)[-1] != RECORDS_LAYOUT:
        prefix = (prefix + "/" + RECORDS_LAYOUT) if prefix else RECORDS_LAYOUT
    return "s3", match.group(1), prefix


# ----------------------------------------------------------------------------------------------- output observation

class Observer:
    """Progress, metrics and the last line, read from the redacted output."""

    def __init__(self, observe):
        observe = observe if isinstance(observe, dict) else {}
        progress = observe.get("progress")
        if isinstance(progress, dict):
            self.unit = progress.get("unit")
            progress = progress.get("log_pattern")
        else:
            self.unit = None
        metrics = observe.get("metrics") if isinstance(observe.get("metrics"), dict) else {}
        self.progress_re = _compile(progress)
        self.metrics_re = _compile(metrics.get("log_pattern"))
        self.metrics_file = metrics.get("file")
        self.metrics_format = metrics.get("format")
        self.result_template = metrics.get("result")
        self.progress = None
        self.matches = []
        self.last_line = ""
        self._lock = threading.Lock()

    def feed(self, line):
        stripped = line.strip()
        if not stripped:
            return
        with self._lock:
            self.last_line = stripped[-LAST_LINE_LIMIT:]
            if self.progress_re is not None:
                found = self.progress_re.search(line)
                if found:
                    groups = found.groupdict()
                    try:
                        self.progress = {"current": int(groups.get("current")), "total": int(groups.get("total"))}
                    except (TypeError, ValueError):
                        pass
            if self.metrics_re is not None:
                found = self.metrics_re.search(line)
                if found:
                    groups = {k: v for k, v in found.groupdict().items() if v is not None}
                    if self.metrics_format == "json-lines" and "json" in groups:
                        try:
                            parsed = json.loads(groups["json"])
                        except ValueError:
                            parsed = None
                        groups = parsed if isinstance(parsed, dict) else {}
                    if groups:
                        self.matches.append(groups)
                        del self.matches[:-20]

    def snapshot(self):
        with self._lock:
            return dict(self.progress) if self.progress else None, self.last_line

    def results(self, local_dir):
        """``(metrics, result)`` for the status."""
        with self._lock:
            matches = [dict(m) for m in self.matches]
            progress = dict(self.progress) if self.progress else {}
        metrics = {}
        if self.metrics_file and local_dir:
            metrics = _read_metrics_file(local_dir, self.metrics_file, self.metrics_format)
        if not metrics and matches:
            metrics = {"runs": matches} if self.metrics_format == "json-lines" else matches[-1]
        result = None
        if self.result_template:
            if "runs" in metrics and isinstance(metrics["runs"], list):
                parts = [render_template(self.result_template, _scalars(m)) for m in metrics["runs"]]
                parts = [p for p in parts if p]
                result = "; ".join(parts) if parts else None
            else:
                values = dict(progress)
                values.update(_scalars(metrics))
                result = render_template(self.result_template, values)
        if result:
            result = redact_text(result)[:RESULT_LIMIT]
        return _flat_metrics(metrics), result


def _compile(pattern):
    if not pattern or not isinstance(pattern, str):
        return None
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _scalars(data):
    return {str(k): v for k, v in (data or {}).items() if isinstance(v, (str, int, float, bool)) or v is None}


def _flat_metrics(metrics):
    """The metrics for the status: scalar values only, at most 64 of them, strings of at most 200 characters.
    JSON-lines runs become ``<run>.<name>`` keys (``<run>`` is the run's ``run`` field, else its position)."""
    flat = {}

    def put(key, value):
        if len(flat) >= 64 or not (isinstance(value, (str, int, float, bool)) or value is None):
            return
        flat[str(key)[:64]] = redact_text(value)[:200] if isinstance(value, str) else value

    runs = metrics.get("runs") if isinstance(metrics, dict) else None
    if isinstance(runs, list):
        for index, run in enumerate(runs):
            label = run.get("run") if isinstance(run.get("run"), str) else ""
            label = label if re.match(r"^[A-Za-z0-9_.-]{1,32}$", label) else str(index)
            for key, value in run.items():
                if key != "run":
                    put("%s.%s" % (label, key), value)
    elif isinstance(metrics, dict):
        for key, value in metrics.items():
            put(key, value)
    return flat


def _read_metrics_file(local_dir, name, fmt):
    name = str(name)
    if name.startswith("/") or ".." in name.split("/"):
        return {}
    path = os.path.join(local_dir, name)
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return {}
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(METRICS_FILE_LIMIT)
    except OSError:
        return {}
    try:
        if fmt == "csv":
            import csv

            rows = list(csv.DictReader(text.splitlines()))
            return dict(rows[-1]) if rows else {}
        if fmt == "json-lines":
            lines = [line for line in text.splitlines() if line.strip()]
            parsed = json.loads(lines[-1]) if lines else {}
        else:
            parsed = json.loads(text)
    except (ValueError, IndexError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ----------------------------------------------------------------------------------------------- PID 1 reaping

def zombie_children(parent, proc="/proc"):
    """Process ids of zombie children of ``parent`` (Linux ``/proc``; empty elsewhere)."""
    found = []
    try:
        names = os.listdir(proc)
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "stat"), "r") as handle:
                stat = handle.read()
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2:].split()
        if len(fields) >= 2 and fields[0] == "Z" and fields[1] == str(parent):
            found.append(int(name))
    return found


class Reaper:
    """Reaps orphaned processes when this program is PID 1 (EKS and local runs), without ever touching a process
    that is tracked (the workload and the AWS CLI helpers, whose exit codes ``subprocess`` reads itself)."""

    def __init__(self, enabled, scanner=None, waiter=None):
        self.enabled = enabled
        self.lock = threading.Lock()
        self.tracked = set()
        self.reaped = 0
        self._scanner = scanner or (lambda: zombie_children(os.getpid()))
        self._waiter = waiter or (lambda pid: os.waitpid(pid, os.WNOHANG))

    def spawn(self, *args, **kwargs):
        """``subprocess.Popen`` whose child is tracked from the moment it exists."""
        with self.lock:
            child = subprocess.Popen(*args, **kwargs)
            self.tracked.add(child.pid)
        return child

    def release(self, pid):
        with self.lock:
            self.tracked.discard(pid)

    def reap(self):
        if not self.enabled:
            return 0
        count = 0
        with self.lock:
            for pid in self._scanner():
                if pid in self.tracked:
                    continue
                try:
                    self._waiter(pid)
                    count += 1
                except OSError:
                    pass
        self.reaped += count
        return count


# ----------------------------------------------------------------------------------------------- lock-free signalling

class Flag:
    """A flag that signal handlers may set. ``threading.Event.set`` takes a lock, and a handler that runs while
    the main thread holds that lock would wait for itself forever; a plain attribute never blocks."""

    def __init__(self):
        self.value = False

    def set(self):
        self.value = True

    def is_set(self):
        return self.value


class Waker:
    """Wakes the supervisor loop from signal handlers and from threads, without a lock: a byte in a pipe."""

    def __init__(self):
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        os.set_blocking(self.write_fd, False)

    def set(self):
        try:
            os.write(self.write_fd, b"w")
        except OSError:                # the pipe is full: a wake-up is pending anyway
            pass

    def wait(self, timeout):
        try:
            ready = select.select([self.read_fd], [], [], max(0.0, timeout))[0]
        except (OSError, ValueError):
            time.sleep(min(max(0.0, timeout), 0.2))
            return
        if ready:
            try:
                while os.read(self.read_fd, 4096):
                    pass
            except OSError:
                pass


# ----------------------------------------------------------------------------------------------- the run

class Run:
    """One run of the workload under the contract."""

    def __init__(self, contract, environ, args, original, stdout=None, stderr=None, which=None, boto3_loader=None,
                 clock=None, mono=None):
        self.contract = contract
        self.environ = dict(environ)
        self.args = list(args)
        self.original = original if isinstance(original, dict) else {}
        self.stdout = stdout or _binary(sys.stdout)
        self.stderr = stderr or _binary(sys.stderr)
        self.which = which or shutil.which
        self.boto3_loader = boto3_loader or _import_boto3
        self.clock = clock or time.time
        self.mono = mono or time.monotonic
        self.backend = detect_backend(self.environ)
        self.entry = str(contract.get("entry") or "")
        self.outputs = contract.get("outputs") if isinstance(contract.get("outputs"), dict) else {}
        self.reaper = Reaper(os.getpid() == 1)
        self.observer = Observer(contract.get("observe"))
        self.redactors = {"stdout": LineRedactor(), "stderr": LineRedactor()}
        self.notes = []                # PAI_RUN_DEGRADED and PAI_RUN_WARN reasons, for the status
        self.warned = set()
        self.degraded = False
        self.first_said = False        # the "PAI_RUN <run id> ..." line is the first line of the job's log
        self.pending = []
        self.s3 = None                 # the S3 store (boto3 or the AWS CLI), when one exists
        self.s3_checked = False
        self.records = None            # (store, bucket, prefix) of the run records
        self.records_ok = False
        self.outputs_ok = False
        self.child = None
        self.signal = None             # SIGTERM or SIGINT received from the platform
        self.finishing = False
        self.stop_uploads = Flag()     # a platform signal: no new file uploads at the end
        self.sync_stop = Flag()        # the workload ended: the periodic sync starts no new file
        self.wake = Waker()            # signal handlers and threads wake the supervisor loop
        self.upload_lock = threading.Lock()
        self.synced = {}               # path -> (size, mtime_ns) already copied to partial/
        self.partial_uploaded = False
        self.log_lock = threading.Lock()
        self.err_lock = threading.Lock()
        self.log_buffer = bytearray()
        self.log_dropped = 0
        self.log_uploaded = 0
        self.log_parts = 0
        self.log_rotating = None       # (key, bytearray) once the cap is reached
        self.log_failures = 0
        self.readers = []
        self.start_wall = self.clock()
        self.start_mono = self.mono()
        self.created_at = utc_iso(self.start_wall)
        self.run_id = None
        self.run_source = None
        self.attempt = attempt_label(self.environ, self.backend)
        self.meta = _meta(self.environ.get("PAI_RUN_META"))
        self.job = None                # the Batch job of DescribeJobs, when it answered
        self.owner = {"user": None, "verified": False, "source": "unknown"}
        self.prefix = None
        self.outputs_uri = None
        self.budget = None
        self.budget_source = "none"
        self.grace = 0
        self.soft_at = None            # monotonic time of the soft deadline
        self.hard_at = None            # monotonic time of the end of the budget

    # ------------------------------------------------------------------ console and log copy

    def say(self, line, first=False):
        """A line of the wrapper itself, on stderr and in the log copy. Until the ``PAI_RUN <run id>`` line
        (``first``) is out, other lines wait, so that it is the first line of the job's log."""
        data = (redact_text(line) + "\n").encode("utf-8", "replace")
        if not first and not self.first_said:
            self.pending.append(data)
            return
        lines = [data]
        if first:
            self.first_said = True
            lines += self.pending
            self.pending = []
        for item in lines:
            with self.err_lock:
                _write(self.stderr, item)
            self._append_log(item)

    def flush_pending(self):
        """Prints the waiting lines (a refusal or an early failure: there is no first line)."""
        for item in self.pending:
            with self.err_lock:
                _write(self.stderr, item)
        self.pending = []

    def note(self, prefix, reason):
        self.notes.append(reason)
        if prefix == "PAI_RUN_DEGRADED":
            self.degraded = True
        self.say("%s %s" % (prefix, reason))

    def warn_once(self, what, reason):
        if what not in self.warned:
            self.warned.add(what)
            self.note("PAI_RUN_WARN", reason)

    def _append_log(self, data):
        with self.log_lock:
            self.log_buffer += data
            overflow = len(self.log_buffer) - BUFFER_LIMIT_BYTES
            if overflow > 0:
                del self.log_buffer[:overflow]
                self.log_dropped += overflow
            full = len(self.log_buffer) >= PART_BYTES
        if full:
            self.wake.set()

    def _pump(self, fd, stream, name):
        redactor = self.redactors[name]
        pending = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except InterruptedError:
                continue
            except OSError:
                break
            if not chunk:
                break
            pending += chunk
            pending = self._emit(pending, stream, redactor)
        if pending:
            self._emit_segment(pending, b"", stream, redactor)
        try:
            os.close(fd)
        except OSError:
            pass
        self.wake.set()                # the workload closed its output: it has most likely ended

    def _emit(self, pending, stream, redactor):
        start = 0
        for match in re.finditer(b"[\r\n]", pending):
            self._emit_segment(pending[start:match.start()], match.group(0), stream, redactor)
            start = match.end()
        rest = pending[start:]
        while len(rest) >= LINE_LIMIT_BYTES:
            self._emit_segment(rest[:LINE_LIMIT_BYTES], b"", stream, redactor)
            rest = rest[LINE_LIMIT_BYTES:]
        return rest

    def _emit_segment(self, raw, terminator, stream, redactor):
        text = raw.decode("utf-8", "replace")
        clean = redactor(text) if text else text
        data = clean.encode("utf-8", "replace") + terminator
        if stream is self.stderr:
            with self.err_lock:
                _write(stream, data)
        else:
            _write(stream, data)
        self._append_log(data)
        if clean:
            self.observer.feed(clean)

    # ------------------------------------------------------------------ storage

    def spawn_helper(self, argv, environ, timeout):
        """Run an AWS CLI helper: ``(returncode, stdout, stderr)``; returncode None after a timeout."""
        try:
            child = self.reaper.spawn(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=environ)
        except OSError as exc:
            return 127, "", str(exc)
        try:
            out, err = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            out, err = child.communicate()
            self.reaper.release(child.pid)
            return None, "", "timed out"
        self.reaper.release(child.pid)
        return child.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def s3_store(self):
        """boto3 in this interpreter, else the AWS CLI on PATH, else None (degraded)."""
        if self.s3_checked:
            return self.s3
        self.s3_checked = True
        module = self.boto3_loader()
        if module is not None:
            try:
                self.s3 = Boto3Store(module)
                return self.s3
            except Exception as exc:  # noqa: BLE001 - a broken boto3 falls back to the AWS CLI
                self.notes.append("boto3 unusable (%s)" % type(exc).__name__)
        path = self.which("aws", path=self.environ.get("PATH"))
        if path:
            self.s3 = AwsCliStore(path, self.spawn_helper)
        return self.s3

    def _put_json(self, rel, document, if_none_match=False):
        store, bucket, prefix = self.records
        key = (prefix + "/" + rel) if prefix else rel
        data = (json.dumps(document, indent=1, sort_keys=True) + "\n").encode("utf-8")
        store.put_bytes(bucket, key, data, "application/json", if_none_match)

    def _get_json(self, rel):
        store, bucket, prefix = self.records
        key = (prefix + "/" + rel) if prefix else rel
        return json.loads(store.get_bytes(bucket, key).decode("utf-8"))

    def _safe_record(self, what, rel, document):
        if not self.records_ok:
            return False
        try:
            self._put_json(rel, document)
            return True
        except StoreError as exc:
            self.warn_once(what, "cannot write the %s (%s)" % (what, exc.code))
        except Exception as exc:  # noqa: BLE001 - records never stop the run
            self.warn_once(what, "cannot write the %s (%s)" % (what, type(exc).__name__))
        return False

    # ------------------------------------------------------------------ preparation (before the workload)

    def prepare(self):
        """Everything before the workload starts. Raises Refusal for the deliberate refusals (exit 64)."""
        if not ENTRY_ID_RE.match(self.entry):
            self.note("PAI_RUN_DEGRADED", "the contract names no valid entry; running without records")
            self.entry = "unknown"
        self.run_id, self.run_source = derive_run_id(self.entry, self.environ, self.backend, self.start_wall)
        self.environ["PAI_RUN_ID"] = self.run_id
        self._identify_owner()
        rendered, self.prefix, self.outputs_uri = render_outputs(self.outputs, self.run_id)
        self.environ.update(rendered)
        if "PYTHONUNBUFFERED" not in self.environ:
            self.environ["PYTHONUNBUFFERED"] = "1"
        self.environ["PAI_RUN_ACTIVE"] = "1"
        self._open_outputs()
        self._open_records()
        first_start = self._start_record()
        self._plan_deadline(first_start)
        records_uri = self._records_uri()
        self.say("PAI_RUN %s entry=%s outputs=%s records=%s" % (
            self.run_id, self.entry, (self.outputs_uri + "/") if self.outputs_uri else "(local)",
            records_uri or "(none)"), first=True)
        if self.budget:
            self.say("PAI_RUN budget %ds (%s); soft deadline %ds before its end" % (
                self.budget, self.budget_source, self.grace))
        self._write_status("running")
        self._heartbeat()

    def _identify_owner(self):
        claimed = self.meta.get("by") if isinstance(self.meta.get("by"), str) else None
        if self.backend == "batch":
            self.job, state = self._describe_job()
            if self.job is not None:
                name = str(self.job.get("jobName") or "")
                if self.run_source == "PAI_RUN_ID" and name and name != self.run_id:
                    raise Refusal("PAI_RUN_REFUSED PAI_RUN_ID %s differs from the Batch job name %s; nothing ran"
                                  % (self.run_id, name[:128]))
                owner = (self.job.get("tags") or {}).get("edh:JobOwner")
                if owner:
                    self.owner = {"user": str(owner), "verified": True, "source": "edh-tag"}
                    return
            elif state == "denied":
                self.notes.append("DescribeJobs denied: the owner is not verified")
        elif self.backend == "eks" and self.environ.get("PAI_EDH_OWNER"):
            self.owner = {"user": str(self.environ["PAI_EDH_OWNER"]), "verified": True, "source": "edh-label"}
            return
        elif self.backend == "local":
            self.owner = {"user": _local_user(), "verified": False, "source": "local"}
            return
        if claimed:
            self.owner = {"user": claimed[:64], "verified": False, "source": "claimed"}

    def _describe_job(self):
        job_id = str(self.environ.get("AWS_BATCH_JOB_ID") or "")
        store = self.s3_store()
        if not job_id or store is None or not hasattr(store, "describe_job"):
            return None, "unavailable"
        try:
            return store.describe_job(job_id), "ok"
        except StoreError as exc:
            return None, "denied" if exc.denied else "error"
        except Exception:  # noqa: BLE001
            return None, "error"

    def _open_outputs(self):
        bucket = str(self.outputs.get("bucket") or "")
        if not bucket:
            return
        if not BUCKET_RE.match(bucket) or not KEY_PART_RE.match(self.prefix):
            self.note("PAI_RUN_WARN", "the contract's outputs are not a valid S3 location; no partial uploads")
            return
        self.outputs_ok = self.s3_store() is not None

    def _open_records(self):
        location = parse_location(self.contract.get("records"))
        if self.contract.get("records") in (None, ""):
            self.note("PAI_RUN_DEGRADED", "the contract names no records location; no records are written")
            return
        if location is None:
            self.note("PAI_RUN_DEGRADED", "the contract's records location is not usable; no records are written")
            return
        kind, bucket, prefix = location
        if self.entry == "unknown":
            return
        if kind == "file":
            self.records = (FileStore(bucket), "", prefix)
        else:
            store = self.s3_store()
            if store is None:
                self.note("PAI_RUN_DEGRADED", "no S3 client")
                return
            if not store.conditional_supported():
                self.note("PAI_RUN_DEGRADED", "the S3 client (%s) has no conditional puts; no records are written "
                                              "(needs a boto3 or AWS CLI from August 2024 or later)" % store.name)
                return
            self.records = (store, bucket, prefix)
        self.records_ok = True

    def _records_uri(self):
        if not self.records_ok:
            return None
        store, bucket, prefix = self.records
        rel = "runs/%s/%s/" % (self.entry, self.run_id)
        key = (prefix + "/" + rel) if prefix else rel
        if store.name == "file":
            return "file://%s/%s" % (store.root.rstrip("/"), key)
        return "s3://%s/%s" % (bucket, key)

    def _run_document(self):
        catalog = CATALOG_RE.match(str(self.environ.get("PAI_CATALOG") or ""))
        version = int(catalog.group(1)) if catalog else 0
        entry = {"id": self.entry, "version": version if version >= 1 else 1,
                 "digest": catalog.group(2) if catalog else "000000000000", "origin": "unknown"}
        backend = {"kind": self.backend}
        edh = {"cluster_id": None, "job_id": None, "k8s_job": None}
        image = {"contract": "v1"}
        limits = {}
        if self.budget_preview():
            limits["max_runtime_s"] = self.budget_preview()
        if self.backend == "batch":
            edh["job_id"] = str(self.environ.get("AWS_BATCH_JOB_ID") or "") or None
            if self.job is not None:
                definition = str(self.job.get("jobDefinition") or "")
                backend["definition_arn"] = definition
                revision = re.search(r":(\d+)$", definition)
                if revision:
                    backend["revision"] = int(revision.group(1))
                queue = str(self.job.get("jobQueue") or "")
                if queue:
                    backend["queue"] = queue.rsplit("/", 1)[-1]
                container = self.job.get("container") if isinstance(self.job.get("container"), dict) else {}
                if container.get("image"):
                    image["uri"] = str(container["image"])
                attempts = (self.job.get("retryStrategy") or {}).get("attempts")
                if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 1:
                    limits["attempts"] = attempts
                edh["cluster_id"] = (self.job.get("tags") or {}).get("edh:ClusterId")
        elif self.backend == "eks":
            edh["k8s_job"] = str(self.environ.get("PAI_EDH_JOB") or "") or None
            edh["k8s_job_uid"] = str(self.environ.get("PAI_EDH_JOB_UID") or "") or None
            namespace = _read_small("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
            if namespace:
                backend["namespace"] = namespace
        settings = {}
        for name in self.contract.get("record_env") or []:
            if isinstance(name, str) and SETTING_NAME_RE.match(name) and name in self.environ and len(settings) < 40:
                settings[name] = redact_text(str(self.environ[name]))[:SETTING_LIMIT]
        meta = self.meta
        if meta:
            tool = "pipeline" if meta.get("pipeline") else ("local" if self.backend == "local" else "cli")
        else:
            tool = "local" if self.backend == "local" else "portal"
        pipeline = None
        if _run_id(meta.get("pipeline")) and re.match(r"^[a-z][a-z0-9-]{0,19}$", str(meta.get("step") or "")):
            pipeline = {"run_id": meta["pipeline"], "step": meta["step"]}
        outputs = {"records_uri": self._records_uri(), "local_dir": _text(self.outputs.get("local_dir"), 1024)}
        if self.outputs_uri:
            outputs["uri"] = self.outputs_uri + "/"
        git = meta.get("git") if isinstance(meta.get("git"), str) and re.match(r"^[0-9a-f]{7,40}$", meta["git"]) \
            else None
        return {
            "schema": "pai.edh.run/v1", "run_id": self.run_id, "created_at": self.created_at,
            "label": _text(meta.get("label"), 40), "entry": entry, "preset": _text(meta.get("preset"), 20),
            "settings": settings, "inputs": {},
            "parents": [p for p in meta.get("parents") or [] if _run_id(p)][:20],
            "rerun_of": meta.get("rerun_of") if _run_id(meta.get("rerun_of")) else None,
            "pipeline": pipeline, "backend": backend, "image": image, "request": None, "limits": limits,
            "owner": self.owner, "edh": edh,
            "source": {"tool": tool, "cli_version": _text(meta.get("cli")), "git_commit": git,
                       "dirty": meta.get("dirty") if isinstance(meta.get("dirty"), bool) else None},
            "outputs": outputs,
        }

    def budget_preview(self):
        job_timeout = ((self.job or {}).get("timeout") or {}).get("attemptDurationSeconds")
        return budget_seconds(self.contract, self.environ, self.backend, job_timeout)[0]

    def _start_record(self):
        """Writes run.json with If-None-Match. Returns the first start (POSIX time) of this run, which is the
        record's ``created_at`` when an earlier attempt or pod wrote it."""
        if not self.records_ok:
            return None
        document = self._run_document()
        delay = 0.5
        for attempt in range(6):
            try:
                self._put_json("runs/%s/%s/run.json" % (self.entry, self.run_id), document, if_none_match=True)
                break
            except StoreError as exc:
                if exc.conflict and attempt < 5:
                    time.sleep(delay)
                    delay *= 2
                    continue
                if exc.precondition:
                    return self._resume_record()
                if exc.denied:
                    self.note("PAI_RUN_DEGRADED", "the run records are not writable (%s); no records are written"
                              % exc.code)
                elif exc.code == "Unsupported":
                    self.note("PAI_RUN_DEGRADED", "the S3 client cannot make conditional puts; no records are "
                                                  "written")
                else:
                    self.note("PAI_RUN_DEGRADED", "cannot write the run record (%s); no records are written"
                              % exc.code)
                self.records_ok = False
                return None
        self._safe_record("index", self._index_key(), self._index_document("running"))
        return None

    def _resume_record(self):
        """run.json exists: continue only for the same Batch job (a retry attempt) or the same EKS Job (a
        replacement pod), else refuse (exit 64)."""
        existing = None
        for attempt in range(3):
            try:
                existing = self._get_json("runs/%s/%s/run.json" % (self.entry, self.run_id))
                break
            except (StoreError, ValueError):
                time.sleep(0.5 * (attempt + 1))
        if not isinstance(existing, dict):
            raise Refusal("PAI_RUN_CONFLICT run id %s already has a run record that cannot be read; nothing ran"
                          % self.run_id)
        edh = existing.get("edh") if isinstance(existing.get("edh"), dict) else {}
        same = False
        if self.backend == "batch":
            mine = str(self.environ.get("AWS_BATCH_JOB_ID") or "")
            same = bool(mine) and edh.get("job_id") == mine
        elif self.backend == "eks":
            mine = str(self.environ.get("PAI_EDH_JOB_UID") or "")
            same = bool(mine) and edh.get("k8s_job_uid") == mine
        if not same:
            raise Refusal("PAI_RUN_CONFLICT run id %s is already used by another job; nothing ran" % self.run_id)
        created = str(existing.get("created_at") or "")
        if parse_iso(created) is not None:
            self.created_at = created
        self.say("PAI_RUN resuming %s (attempt %s; the run record exists from %s)"
                 % (self.run_id, self.attempt, self.created_at))
        self._safe_record("index", self._index_key(), self._index_document("running"))
        return parse_iso(self.created_at)

    def _plan_deadline(self, first_start):
        job_timeout = ((self.job or {}).get("timeout") or {}).get("attemptDurationSeconds")
        self.budget, self.budget_source = budget_seconds(self.contract, self.environ, self.backend, job_timeout)
        if not self.budget:
            return
        self.grace = upload_grace(self.contract, self.budget)
        submitted = parse_iso(self.meta.get("submitted")) if self.meta else None
        hard_wall = hard_deadline_wall(self.backend, self.budget, self.start_wall, first_start, submitted,
                                       self.contract.get("startup_s"))
        now_wall, now_mono = self.clock(), self.mono()
        self.hard_at = now_mono + (hard_wall - now_wall)
        self.soft_at = self.hard_at - self.grace

    def _index_key(self):
        return "index/%s/%s/%s.json" % (self.created_at[:7], self.entry, self.run_id)

    def _index_document(self, state, ended=None, runtime=None, result=None):
        return {"schema": "pai.edh.run-index/v1", "run_id": self.run_id, "entry": self.entry,
                "owner": {"user": self.owner.get("user"), "verified": bool(self.owner.get("verified"))},
                "source": self._run_source_tool(), "state": state, "created_at": self.created_at,
                "ended_at": ended, "runtime_s": runtime, "result": result,
                "outputs_uri": (self.outputs_uri + "/") if self.outputs_uri else None, "cost_estimate": None}

    def _run_source_tool(self):
        if self.meta:
            return "pipeline" if self.meta.get("pipeline") else ("local" if self.backend == "local" else "cli")
        return "local" if self.backend == "local" else "portal"

    # ------------------------------------------------------------------ the workload

    def command(self):
        override = self.contract.get("entrypoint")
        if isinstance(override, list) and override and all(isinstance(a, str) for a in override):
            entrypoint = list(override)
        else:
            entrypoint = [a for a in self.original.get("Entrypoint") or [] if isinstance(a, str)]
        return entrypoint + self.args

    def start(self):
        argv = self.command()
        if not argv:
            return EXIT_NOT_FOUND, "the image has no ENTRYPOINT and the job has no command"
        try:
            self.child = self.reaper.spawn(argv, stdin=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           env=self.environ, start_new_session=True, close_fds=True)
        except FileNotFoundError:
            return EXIT_NOT_FOUND, "command not found: %s" % argv[0][:200]
        except PermissionError:
            return EXIT_NOT_EXECUTABLE, "command not executable: %s" % argv[0][:200]
        except OSError as exc:
            return EXIT_NOT_EXECUTABLE, "cannot start %s: %s" % (argv[0][:200], exc.strerror or exc)
        for pipe, stream, name in ((self.child.stdout, self.stdout, "stdout"), (self.child.stderr, self.stderr,
                                                                                 "stderr")):
            fd = os.dup(pipe.fileno())
            pipe.close()
            reader = threading.Thread(target=self._pump, args=(fd, stream, name), name="pai-run-" + name)
            reader.daemon = True
            reader.start()
            self.readers.append(reader)
        return None, None

    def signal_child(self, number):
        """Signals the workload's process group. Safe in a signal handler: no lock, only kill()."""
        # Once the workload is reaped its process id may be reused: then nothing is signalled any more.
        child = self.child
        if child is None or child.returncode is not None:
            return
        try:
            os.killpg(child.pid, number)
        except OSError:
            try:
                os.kill(child.pid, number)
            except OSError:
                pass

    def on_signal(self, number, frame):
        if number in (signal.SIGTERM, signal.SIGINT):
            if self.signal is None:
                self.signal = number
            self.stop_uploads.set()
        self.signal_child(number)
        self.wake.set()

    def on_child_signal(self, number, frame):
        self.wake.set()

    def install_signals(self):
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1, signal.SIGUSR2,
                       signal.SIGQUIT):
            try:
                signal.signal(number, self.on_signal)
            except (ValueError, OSError):
                pass
        try:                           # wakes the loop when the workload ends; as PID 1 it also triggers reaping
            signal.signal(signal.SIGCHLD, self.on_child_signal)
        except (ValueError, OSError, AttributeError):
            pass

    def wait_child(self, seconds):
        deadline = self.mono() + seconds
        while self.child.poll() is None and self.mono() < deadline:
            self.reaper.reap()
            time.sleep(0.2)
        return self.child.poll()

    def supervise(self):
        """Waits for the workload; returns how the run ends: ``("exit", code)``, ``("deadline", None)`` or
        ``("signal", number)``."""
        log_sync = positive_int(self.contract.get("log_sync_seconds")) or LOG_SYNC_SECONDS.get(self.backend, 60)
        sync_every = positive_int(self.contract.get("sync_interval_seconds") or self.outputs.get("sync_interval"))
        now = self.mono()
        next_heartbeat = now + HEARTBEAT_SECONDS
        next_log = now + log_sync
        collect = self.contract.get("collect_on_failure")
        next_sync = now + sync_every if sync_every and self.outputs_ok and collect else None
        syncer = None
        while True:
            if self.signal is not None:
                return "signal", self.signal
            returncode = self.child.poll()
            if returncode is not None:
                return "exit", returncode
            now = self.mono()
            if self.soft_at is not None and now >= self.soft_at:
                return "deadline", None
            try:
                if now >= next_heartbeat:
                    self._heartbeat()
                    next_heartbeat = now + HEARTBEAT_SECONDS
                if now >= next_log or self._log_size() >= PART_BYTES:
                    self.flush_logs()
                    next_log = now + log_sync
                if next_sync is not None and now >= next_sync:
                    if syncer is None or not syncer.is_alive():      # a sync longer than the interval skips a turn
                        syncer = threading.Thread(target=self._sync_outputs, name="pai-run-sync")
                        syncer.daemon = True
                        syncer.start()
                    next_sync = now + sync_every
                self.reaper.reap()
            except Exception as exc:  # noqa: BLE001 - the supervisor never stops the workload
                self.warn_once("supervisor", "supervisor error (%s)" % type(exc).__name__)
            waits = [1.0, next_heartbeat - now, next_log - now]
            if self.soft_at is not None:
                waits.append(self.soft_at - now)
            if next_sync is not None:
                waits.append(next_sync - now)
            self.wake.wait(max(0.05, min(waits)))

    def upload_deadline(self):
        """Monotonic time after which no new file upload starts: the end of the budget minus a reserve for the final
        log part and the status (15 s, but at most a quarter of the upload grace); None without a budget."""
        if self.hard_at is None:
            return None
        return self.hard_at - min(END_RESERVE_SECONDS, max(0.5, self.grace / 4.0))

    def _sync_outputs(self):
        try:
            self.upload_collect("sync", self.upload_deadline())
        except Exception as exc:  # noqa: BLE001
            self.note("PAI_RUN_WARN", "periodic output sync failed (%s)" % type(exc).__name__)

    def drain(self, seconds=DRAIN_SECONDS):
        deadline = self.mono() + seconds
        for reader in self.readers:
            reader.join(max(0.0, deadline - self.mono()))

    # ------------------------------------------------------------------ uploads

    def _log_size(self):
        with self.log_lock:
            return len(self.log_buffer)

    def flush_logs(self):
        """Uploads the buffered output as the next append-only part (``part-<attempt>-<00001>.log``)."""
        with self.log_lock:
            data = bytes(self.log_buffer)
            del self.log_buffer[:]
        if not data or not self.records_ok:
            return
        store, bucket, prefix = self.records
        base = "logs/%s/%s/part-%s-" % (self.entry, self.run_id, self.attempt)
        try:
            if self.log_rotating is not None or self.log_uploaded + len(data) > LOG_CAP_BYTES:
                if self.log_rotating is None:
                    self.log_rotating = ("%s%05d.log" % (base, self.log_parts + 1), bytearray())
                key, tail = self.log_rotating
                tail += data
                del tail[:max(0, len(tail) - PART_BYTES)]
                store.put_bytes(bucket, (prefix + "/" + key) if prefix else key, bytes(tail), "text/plain")
                return
            key = "%s%05d.log" % (base, self.log_parts + 1)
            store.put_bytes(bucket, (prefix + "/" + key) if prefix else key, data, "text/plain")
            self.log_parts += 1
            self.log_uploaded += len(data)
        except Exception as exc:  # noqa: BLE001 - keep the data for the next try
            self.log_failures += 1
            with self.log_lock:
                self.log_buffer[:0] = data
                overflow = len(self.log_buffer) - BUFFER_LIMIT_BYTES
                if overflow > 0:
                    del self.log_buffer[:overflow]
                    self.log_dropped += overflow
            if self.log_failures in (1, 10, 100):
                code = exc.code if isinstance(exc, StoreError) else type(exc).__name__
                self.note("PAI_RUN_WARN", "cannot upload a log part (%s); retrying later" % code)

    def _heartbeat(self):
        if not self.records_ok:
            return
        progress, last = self.observer.snapshot()
        if progress and progress.get("total"):
            progress["percent"] = int(100 * progress["current"] / max(1, progress["total"]))
            if self.observer.unit:
                progress["unit"] = str(self.observer.unit)
        self._safe_record("heartbeat", "runs/%s/%s/heartbeat.json" % (self.entry, self.run_id),
                          {"schema": "pai.edh.run-heartbeat/v1", "run_id": self.run_id, "time": utc_iso(self.clock()),
                           "attempt": self.attempt, "progress": progress, "last_line": last,
                           "uptime_s": int(self.mono() - self.start_mono)})

    def upload_collect(self, reason, deadline=None):
        """Copies the files of ``collect_on_failure`` to ``<prefix>/partial/<path>`` (newest first; unchanged files
        are skipped). ``deadline`` is a monotonic time after which no new file is started."""
        roots = [p for p in self.contract.get("collect_on_failure") or [] if isinstance(p, str) and p.startswith("/")]
        summary = {"files": 0, "bytes": 0, "failed": 0, "skipped": 0, "stopped": False}
        if not roots or not self.outputs_ok:
            return summary
        with self.upload_lock:
            files = []
            for root in roots:
                files.extend(_regular_files(root))
            files.sort(key=lambda item: item[1].st_mtime, reverse=True)
            bucket = str(self.outputs.get("bucket"))
            stop = self.sync_stop if reason == "sync" else self.stop_uploads
            for path, info in files:
                if stop.is_set() or (deadline is not None and self.mono() >= deadline):
                    summary["stopped"] = True
                    break
                signature = (info.st_size, info.st_mtime_ns)
                if self.synced.get(path) == signature:
                    summary["skipped"] += 1
                    continue
                key = "%s/partial/%s" % (self.prefix, path.lstrip("/"))
                remaining = None if deadline is None else max(1.0, deadline - self.mono())
                try:
                    self.s3.put_file(bucket, key, path, remaining)
                except Exception:  # noqa: BLE001 - one failed file does not stop the others
                    summary["failed"] += 1
                    continue
                self.synced[path] = signature
                summary["files"] += 1
                summary["bytes"] += info.st_size
                self.partial_uploaded = True
        if reason != "sync":
            self.say("PAI_RUN partial outputs: %d files, %d bytes uploaded to %s/partial/%s" % (
                summary["files"], summary["bytes"], self.outputs_uri,
                " (stopped before the end)" if summary["stopped"] else ""))
        if summary["failed"]:
            text = "%d files could not be copied to partial/" % summary["failed"]
            if reason == "sync":
                self.warn_once("sync", text + " (periodic sync; retried at the next one)")
            else:
                self.note("PAI_RUN_WARN", text)
        return summary

    def manifest(self):
        if not self.outputs_ok:
            return None
        try:
            items, truncated = self.s3.list(str(self.outputs.get("bucket")), self.prefix + "/", MANIFEST_LIMIT)
        except Exception as exc:  # noqa: BLE001
            code = exc.code if isinstance(exc, StoreError) else type(exc).__name__
            self.note("PAI_RUN_WARN", "cannot list the outputs (%s)" % code)
            return None
        start = len(self.prefix) + 1
        rows = [{"key": key[start:] if key.startswith(self.prefix + "/") else key, "size": size}
                for key, size in items]
        if truncated:
            self.warn_once("manifest", "the outputs hold more than %d objects; the manifest lists the first ones"
                           % MANIFEST_LIMIT)
        return {"manifest": rows, "total_bytes": sum(r["size"] for r in rows)}

    # ------------------------------------------------------------------ the end

    def _write_status(self, state, exit_code=None, kind=None, reason=None, ended=None, outputs=None, metrics=None,
                      result=None):
        if not self.records_ok:
            return
        runtime = int(ended - self.start_wall) if ended is not None else None
        out = {"partial": self.partial_uploaded}
        if self.outputs_uri:
            out["uri"] = self.outputs_uri + "/"
        if outputs:
            out.update(outputs)
        status = {
            "schema": "pai.edh.run-status/v1", "run_id": self.run_id, "state": state, "exit_code": exit_code,
            "reason": reason[:300] if reason else None, "kind": kind,
            "timings": {"started_at": utc_iso(self.start_wall), "ended_at": utc_iso(ended) if ended else None,
                        "runtime_s": max(0, runtime) if runtime is not None else None},
            "budget": {"seconds": self.budget, "source": self.budget_source, "grace_s": self.grace or None},
            "outputs": out, "metrics": metrics or {}, "result": result,
            "logs": {"parts": self.log_parts + (1 if self.log_rotating else 0),
                     "truncated": self.log_rotating is not None or self.log_dropped > 0},
            "wrapper": {"version": VERSION, "s3_client": self.s3.name if self.s3 else "none",
                        "degraded": self.degraded},
            "updated_at": utc_iso(self.clock()),
        }
        if self.attempt.isdigit() and int(self.attempt) >= 1:
            status["attempt"] = int(self.attempt)  # EKS pods have no attempt number; their log parts carry the pod
        self._safe_record("status", "runs/%s/%s/status.json" % (self.entry, self.run_id), status)

    def finish(self, state, exit_code, kind, reason):
        """Final log part, manifest, metrics, status and index; returns the exit code."""
        self.finishing = True
        self.drain(DRAIN_SECONDS if state != "cancelled" else 2.0)
        outputs = self.manifest() if state != "cancelled" else None
        metrics, result = self.observer.results(self.outputs.get("local_dir"))
        ended = self.clock()
        runtime = int(ended - self.start_wall)
        self.say("PAI_RUN_END %s state=%s exit=%d runtime=%ds%s" % (
            self.run_id, state, exit_code, runtime, (" result=" + result) if result else ""))
        self.flush_logs()
        self._heartbeat()              # the last progress and line, for readers of the finished run
        self._write_status(state, exit_code, kind, reason, ended, outputs, metrics, result)
        self._safe_record("index", self._index_key(), self._index_document(state, utc_iso(ended), runtime, result))
        return exit_code

    def end_exit(self, returncode):
        code = exit_code_of(returncode)
        if code == 0:
            return self.finish("succeeded", 0, None, None)
        if returncode is not None and returncode < 0:
            kind = "oom" if -returncode == signal.SIGKILL else "exit-code"
            reason = "killed by %s" % signal_name(-returncode)
        else:
            kind, reason = "exit-code", "exit %d" % code
        self.drain()
        self.upload_collect("failure", self.upload_deadline())
        return self.finish("failed", code, kind, reason)

    def end_deadline(self):
        self.say("PAI_RUN_DEADLINE %s: the budget of %ds ends in %ds; stopping the workload to keep its outputs"
                 % (self.run_id, self.budget, self.grace))
        self.signal_child(signal.SIGTERM)
        if self.wait_child(min(SOFT_KILL_WAIT_MAX, self.grace / 2.0)) is None:
            self.signal_child(signal.SIGKILL)
            self.wait_child(10.0)
        self.drain()
        self.upload_collect("deadline", self.upload_deadline())
        reason = "stopped at the soft deadline (budget %ds from %s)" % (self.budget, self.budget_source)
        return self.finish("timed-out", EXIT_SOFT_DEADLINE, "timeout", reason)

    def end_signal(self, number):
        if self.wait_child(PLATFORM_SIGNAL_WAIT) is None:
            self.signal_child(signal.SIGKILL)
            self.wait_child(5.0)
        late = self.soft_at is not None and self.mono() >= self.soft_at
        state, kind = ("timed-out", "timeout") if late else ("cancelled", "cancelled")
        return self.finish(state, 128 + number, kind, "terminated by %s" % signal_name(number))

    def end_not_started(self, code, reason):
        self.say("PAI_RUN %s" % reason)
        return self.finish("failed", code, "exit-code", reason)

    def run(self):
        """The whole run after ``prepare``: returns the exit code."""
        if self.signal is not None:
            return self.finish("cancelled", 128 + self.signal, "cancelled", "terminated before the start")
        code, reason = self.start()
        if code is not None:
            return self.end_not_started(code, reason)
        how, value = self.supervise()
        self.sync_stop.set()
        if how == "exit":
            return self.end_exit(value)
        if how == "deadline":
            return self.end_deadline()
        return self.end_signal(value)


# ----------------------------------------------------------------------------------------------- helpers

def _binary(stream):
    return getattr(stream, "buffer", stream)


def _write(stream, data):
    try:
        stream.write(data)
        stream.flush()
    except (OSError, ValueError):
        pass


def _text(value, limit=64):
    return value[:limit] if isinstance(value, str) and value else None


def _run_id(value):
    return isinstance(value, str) and bool(RUN_ID_RE.match(value))


def _meta(text):
    if not text:
        return {}
    try:
        meta = json.loads(str(text)[:4096])
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _local_user():
    for name in ("USER", "LOGNAME"):
        if os.environ.get(name):
            return os.environ[name][:64]
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name[:64]
    except (ImportError, KeyError, OSError):
        return "uid-%d" % os.getuid()


def _read_small(path):
    try:
        with open(path, "r") as handle:
            return handle.read(256).strip() or None
    except OSError:
        return None


def _python_version():
    return "%d.%d.%d" % sys.version_info[:3]


def _regular_files(root):
    """Regular files below ``root`` (or ``root`` itself), never following symbolic links."""
    found = []
    try:
        info = os.lstat(root)
    except OSError:
        return found
    if statmod.S_ISREG(info.st_mode):
        return [(root, info)]
    if not statmod.S_ISDIR(info.st_mode):
        return found
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(folder, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if statmod.S_ISREG(info.st_mode):
                found.append((path, info))
    return found


def _import_boto3():
    try:
        import boto3

        return boto3
    except Exception:  # noqa: BLE001 - ImportError, or a broken installation
        return None


def load_original(path):
    """The base image's ENTRYPOINT, CMD, WorkingDir and User, as the job layer recorded them."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_contract(text):
    contract = json.loads(text)
    if not isinstance(contract, dict):
        raise ValueError("PAI_RUN_CONTRACT is not a JSON object")
    if contract.get("v") != CONTRACT_VERSION:
        raise ValueError("unsupported contract version %r" % (contract.get("v"),))
    return contract


def exec_original(original, args, environ=None, err=None):
    """Replaces this process with the original ENTRYPOINT plus ``args`` (no contract)."""
    entrypoint = [a for a in (original or {}).get("Entrypoint") or [] if isinstance(a, str)]
    argv = entrypoint + list(args)
    err = err or _binary(sys.stderr)
    if not argv:
        _write(err, b"pai-run: the image has no ENTRYPOINT and no command to run\n")
        return EXIT_NOT_FOUND
    # Python ignores SIGPIPE and SIGXFSZ for itself; an exec would pass that on to the workload.
    for name in ("SIGPIPE", "SIGXFSZ"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), signal.SIG_DFL)
            except (ValueError, OSError):
                pass
    try:
        _flush_std()
        if environ is None:
            os.execvp(argv[0], argv)
        else:
            os.execvpe(argv[0], argv, environ)
    except FileNotFoundError:
        _write(err, ("pai-run: command not found: %s\n" % argv[0][:200]).encode("utf-8", "replace"))
        return EXIT_NOT_FOUND
    except OSError as exc:
        _write(err, ("pai-run: cannot run %s: %s\n" % (argv[0][:200], exc.strerror or exc)).encode("utf-8",
                                                                                                    "replace"))
        return EXIT_NOT_EXECUTABLE
    return EXIT_NOT_EXECUTABLE  # pragma: no cover - execvp does not return


def _flush_std():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass


# ----------------------------------------------------------------------------------------------- self-test

def self_test(original, environ=None, which=None, boto3_loader=None, out=None):
    """``pai-run --self-test``: the interpreter, an S3 client with conditional puts, and the original ENTRYPOINT.
    Prints one ``PAI_RUN_SELFTEST`` line per check and returns 0 when all pass."""
    environ = dict(os.environ if environ is None else environ)
    which = which or shutil.which
    out = out or _binary(sys.stdout)
    failed = False

    def line(text):
        _write(out, (text + "\n").encode("utf-8", "replace"))

    good = sys.version_info[:2] >= (3, 8)
    failed |= not good
    line("PAI_RUN_SELFTEST python %s %s %s%s" % ("ok" if good else "fail", sys.executable or "?", _python_version(),
                                               " (isolated)" if sys.flags.isolated else " (not isolated)"))
    helper = Run({"v": 1, "entry": "self-test"}, environ, [], original, which=which, boto3_loader=boto3_loader)
    store = helper.s3_store()
    if store is None:
        failed = True
        line("PAI_RUN_SELFTEST s3-client fail none (needs boto3 in this Python or the AWS CLI on PATH)")
    else:
        if isinstance(store, AwsCliStore):
            store.cli_version()
        conditional = store.conditional_supported()
        failed |= not conditional
        line("PAI_RUN_SELFTEST s3-client %s %s %s (conditional puts %s)" % (
            "ok" if conditional else "fail", store.name, store.version,
            "supported" if conditional else "not supported: update it"))
    entrypoint = [a for a in (original or {}).get("Entrypoint") or [] if isinstance(a, str)]
    cmd = [a for a in (original or {}).get("Cmd") or [] if isinstance(a, str)]
    if not original:
        failed = True
        line("PAI_RUN_SELFTEST entrypoint fail %s is missing or unreadable" % ENTRYPOINT_FILE)
    else:
        target = entrypoint[0] if entrypoint else (cmd[0] if cmd else None)
        what = "entrypoint" if entrypoint else "command"
        if target is None:
            line("PAI_RUN_SELFTEST entrypoint ok none (the job's command runs directly)")
        else:
            resolved = _resolve(target, environ, which)
            failed |= resolved is None
            line("PAI_RUN_SELFTEST entrypoint %s %s %s%s" % (
                "ok" if resolved else "fail", what, target[:200], "" if resolved else " does not resolve"))
    line("PAI_RUN_SELFTEST result %s" % ("fail" if failed else "ok"))
    return 1 if failed else 0


def _resolve(program, environ, which):
    if "/" in program:
        return program if os.path.isfile(program) and os.access(program, os.X_OK) else None
    return which(program, path=environ.get("PATH"))


# ----------------------------------------------------------------------------------------------- main

def parse_args(argv):
    mode, entrypoint_file, args = "run", ENTRYPOINT_FILE, []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--run":
            mode = "run"
        elif arg == "--self-test":
            mode = "self-test"
        elif arg == "--version":
            mode = "version"
        elif arg == "--entrypoint-file" and index + 1 < len(argv):
            entrypoint_file = argv[index + 1]
            index += 1
        elif arg == "--":
            args = argv[index + 1:]
            break
        else:
            args = argv[index:]
            break
        index += 1
    return mode, entrypoint_file, args


def main(argv=None, environ=None):
    argv = sys.argv[1:] if argv is None else argv
    environ = dict(os.environ if environ is None else environ)
    mode, entrypoint_file, args = parse_args(argv)
    original = load_original(entrypoint_file)
    if mode == "version":
        _write(_binary(sys.stdout), ("pai-run %s\n" % VERSION).encode())
        return 0
    if mode == "self-test":
        return self_test(original, environ)
    text = environ.get("PAI_RUN_CONTRACT")
    if not text or environ.get("PAI_RUN_ACTIVE"):
        return exec_original(original, args)
    err = _binary(sys.stderr)
    try:
        contract = parse_contract(text)
    except ValueError as exc:
        _write(err, ("PAI_RUN_DEGRADED invalid PAI_RUN_CONTRACT (%s); running without the contract\n"
                     % str(exc)[:200]).encode("utf-8", "replace"))
        return exec_original(original, args)
    run = None
    try:
        run = Run(contract, environ, args, original)
        run.install_signals()
        run.prepare()
    except Refusal as refusal:
        if run is not None:
            run.flush_pending()
        _write(err, (refusal.line + "\n").encode("utf-8", "replace"))
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - fail open: the workload runs as if the layer were not there
        if run is not None:
            run.flush_pending()
        _write(err, ("PAI_RUN_DEGRADED internal error before the start (%s: %s); running without the contract\n"
                     % (type(exc).__name__, redact_text(str(exc))[:200])).encode("utf-8", "replace"))
        child_env = dict(environ)
        if run is not None and run.run_id:
            child_env["PAI_RUN_ID"] = run.run_id
        child_env["PAI_RUN_ACTIVE"] = "1"
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1, signal.SIGUSR2,
                       signal.SIGQUIT):
            try:
                signal.signal(number, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
        return exec_original(original, args, child_env)
    try:
        return run.run()
    except Exception as exc:  # noqa: BLE001 - after the start: keep the workload's own exit code
        run.say("PAI_RUN_DEGRADED internal error (%s)" % type(exc).__name__)
        if run.child is not None:
            return exit_code_of(run.child.wait())
        return 1


if __name__ == "__main__":
    code = main()
    _remove_temp_dirs()  # os._exit skips atexit
    _flush_std()
    os._exit(code)
