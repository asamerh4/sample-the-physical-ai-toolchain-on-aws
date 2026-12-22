"""Output for ``pai edh``: the ``pai.edh/v1`` JSON envelope, human output, and exit codes.

- With ``--json`` (or ``PAI_EDH_OUTPUT=json``) stdout carries exactly one JSON document::

      {"schema": "pai.edh/v1", "command": "desktop.start", "ok": false, "data": {...},
       "warnings": ["..."], "error": {"code": "edh-error", "exit": 5, "kind": "capacity", "message": "...",
                                      "edh_status": 500, "edh_request_id": "..."}}

  ``fmt="jsonl"`` writes one compact envelope per line (follow and watch modes).
- Without it, results go to stdout as text or tables; warnings and errors go to stderr.
- Everything printed passes ``credentials.redact`` as a second layer behind the allow-list projections.
- Field names are snake_case, times ISO 8601 UTC with ``Z``, money ``{"amount", "currency", "basis"}``.

Exit codes:

== ================= =================================================================================
0  ``ok``            success, including no-ops (already running, already stopped)
1  ``aborted``       the user declined a confirmation or interrupted
2  ``usage``         invalid flags or a CLI-side refusal; a confirmation is needed but not interactive
3  ``auth``          not logged in; token expired, revoked or out of scope; bad password; feature denied
4  ``not-found``     desktop, job, stack, queue or definition not found or not visible
5  ``edh-error``     5xx, ``success: false``, an unexpected answer, insufficient capacity
6  ``timeout``       a wait deadline or HTTP timeout was exceeded
7  ``transport``     DNS, connection or TLS verification failure
8  ``conflict``      the desktop's state forbids the call, duplicate name, limits
9  ``checks-failed`` ``doctor`` found at least one failing check; ``catalog validate`` or ``compile`` found
                     problems
10 ``run-failed``    a followed run, job or pipeline step failed (``error.kind`` says how)
130 ``interrupted``  Ctrl-C while following a run; nothing was cancelled and the run continues
== ================= =================================================================================
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from pai.edh import SCHEMA
from pai.edh.client import EdhCapacityError, EdhConflict, EdhError
from pai.edh.config import EdhConfigError
from pai.edh.credentials import TokenRecord, format_time, redact, redact_obj

EXIT_OK = 0
EXIT_ABORTED = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_EDH_ERROR = 5
EXIT_TIMEOUT = 6
EXIT_TRANSPORT = 7
EXIT_CONFLICT = 8
EXIT_CHECKS_FAILED = 9
EXIT_RUN_FAILED = 10      # a followed run, job or pipeline step failed (error.kind says how)
EXIT_INTERRUPTED = 130    # Ctrl-C while following a run; nothing was cancelled
EXIT_NAMES = {
    EXIT_OK: "ok", EXIT_ABORTED: "aborted", EXIT_USAGE: "usage", EXIT_AUTH: "auth",
    EXIT_NOT_FOUND: "not-found", EXIT_EDH_ERROR: "edh-error", EXIT_TIMEOUT: "timeout",
    EXIT_TRANSPORT: "transport", EXIT_CONFLICT: "conflict", EXIT_CHECKS_FAILED: "checks-failed",
    EXIT_RUN_FAILED: "run-failed", EXIT_INTERRUPTED: "interrupted",
}
ENV_OUTPUT = "PAI_EDH_OUTPUT"

# Allow-list projections. Fields outside these lists are never printed.
DESKTOP_FIELDS = (
    "name", "uuid", "state", "instance_type", "instance_id", "private_ip", "private_dns", "os_family",
    "base_os", "project", "stack_id", "session_type", "schedule", "schedule_preset", "availability",
    "created_at", "state_changed_at", "eta", "last_event", "ssm_ping", "support_hibernation",
    "sharing_enabled", "share_scope", "active_grants_count",
)
DESKTOP_NEVER = frozenset({
    "connection_string", "url", "session_token", "authentication_token", "broker_session_id", "session_id",
    "session_local_admin_password", "session_screenshot_url", "session_thumbnail",
})
TOKEN_FIELDS = ("id", "name", "hint", "expires_at", "renewable", "renewal_count", "max_renewals", "created_at",
                "last_used_at", "scope_sets")
JOB_FIELDS = ("id", "name", "queue", "definition", "status", "status_reason", "created_at", "started_at",
              "stopped_at", "attempts", "log_group", "log_stream", "owner", "region", "timeout_seconds",
              "env_keys")
STACK_FIELDS = ("id", "name", "base_os", "arch", "root_size_gb", "max_root_size_gb", "allowed_instance_types",
                "projects", "share_scope", "budget_linked")


def resolve_format(json_flag: bool = False, environ: Mapping | None = None) -> str:
    """``json`` when ``--json`` is given or ``PAI_EDH_OUTPUT=json``, else ``text``."""
    env = os.environ if environ is None else environ
    return "json" if json_flag or str(env.get(ENV_OUTPUT, "")).lower() == "json" else "text"


def project(obj: Mapping | None, fields: Iterable[str], rename: Mapping[str, str] | None = None) -> dict:
    """Keep only allow-listed fields. ``rename`` maps source keys (EDH names) to output names first."""
    if not isinstance(obj, Mapping):
        return {}
    source = dict(obj)
    for src, dst in (rename or {}).items():
        if src in source and dst not in source:
            source[dst] = source[src]
    wanted = set(fields) - DESKTOP_NEVER
    return {k: source[k] for k in fields if k in wanted and k in source}


def money(amount: float | None, currency: str = "USD", basis: str = "on-demand") -> dict:
    return {"amount": None if amount is None else round(float(amount), 5), "currency": currency, "basis": basis}


def _default(obj: Any) -> Any:
    if isinstance(obj, TokenRecord):
        return obj.public()
    if isinstance(obj, datetime):
        return format_time(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    return str(obj)


def _clean(data: Any) -> Any:
    """JSON-safe, redacted copy."""
    return redact_obj(json.loads(json.dumps(data, default=_default)))


def _catalog_error(exc: BaseException):
    """``exc`` when it is a job-catalog error (``pai.edh.catalog.errors.CatalogError``), else None."""
    try:
        from pai.edh.catalog.errors import CatalogError  # lazy: the catalog package is optional here
    except ImportError:  # pragma: no cover - the package ships with pai
        return None
    return exc if isinstance(exc, CatalogError) else None


def exit_code_for(exc: BaseException) -> int:
    if isinstance(exc, EdhError):
        return int(exc.exit_code)
    catalog = _catalog_error(exc)
    if catalog is not None:
        return int(catalog.exit_code)
    if isinstance(exc, (KeyboardInterrupt,)) or type(exc).__name__ == "Abort":
        return EXIT_ABORTED
    if isinstance(exc, (EdhConfigError, ValueError)):
        return EXIT_USAGE
    if isinstance(exc, TimeoutError):
        return EXIT_TIMEOUT
    return EXIT_EDH_ERROR


def _kind(exc: BaseException) -> str:
    if isinstance(exc, EdhCapacityError):
        return "capacity"
    if isinstance(exc, EdhConflict):
        return "conflict"
    name = type(exc).__name__
    name = name[3:] if name.startswith("Edh") else name
    return "".join(f"-{c.lower()}" if c.isupper() else c for c in name).lstrip("-").replace("-error", "") or "error"


def error_info(exc: BaseException, stage: str | None = None) -> dict:
    """The envelope's ``error`` object for an exception."""
    code = exit_code_for(exc)
    info = {"code": EXIT_NAMES.get(code, "edh-error"), "exit": code, "kind": _kind(exc),
            "message": redact(getattr(exc, "message", None) or str(exc) or type(exc).__name__)}
    catalog = _catalog_error(exc)
    if catalog is not None:
        detail = catalog.error_info()
        info["kind"] = str(detail.get("kind") or info["kind"])
        if detail.get("hint"):
            info["hint"] = redact(str(detail["hint"]))
        if detail.get("findings"):
            info["findings"] = detail["findings"]
    if stage:
        info["stage"] = stage
    if isinstance(exc, EdhError):
        info["edh_status"] = exc.status
        info["edh_request_id"] = exc.request_id
    return info


def envelope(command: str | None, data: Any = None, *, ok: bool = True, warnings: Iterable[str] = (),
             error: Mapping | None = None) -> dict:
    return {"schema": SCHEMA, "command": command, "ok": bool(ok), "data": _clean(data),
            "warnings": [redact(w) for w in warnings], "error": _clean(error) if error else None}


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), default=_default)
    return str(value)


def render_text(data: Any) -> str:
    """Human rendering: a table for a list of objects, ``key: value`` lines for an object."""
    data = _clean(data)
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        if data and all(isinstance(row, dict) for row in data):
            columns = []
            for row in data:
                columns += [k for k in row if k not in columns]
            rows = [[_cell(row.get(c)) for c in columns] for row in data]
            widths = [max(len(c), *(len(r[i]) for r in rows)) for i, c in enumerate(columns)]
            lines = ["  ".join(c.upper().ljust(w) for c, w in zip(columns, widths)).rstrip()]
            lines += ["  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip() for r in rows]
            return "\n".join(lines)
        return "\n".join(_cell(v) for v in data)
    if isinstance(data, dict):
        width = max((len(str(k)) for k in data), default=0)
        return "\n".join(f"{str(k).ljust(width)}  {_cell(v)}".rstrip() for k, v in data.items())
    return _cell(data)


def emit(data: Any, fmt: str = "text", *, command: str | None = None, warnings: Iterable[str] = (),
         error: Mapping | None = None, ok: bool | None = None, stream=None, err_stream=None) -> None:
    """Print a command result. ``fmt`` is ``json``, ``jsonl`` or ``text``."""
    out = stream or sys.stdout
    err = err_stream or sys.stderr
    warnings = list(warnings or ())
    if fmt in ("json", "jsonl"):
        doc = envelope(command, data, ok=(error is None) if ok is None else ok, warnings=warnings, error=error)
        text = json.dumps(doc, indent=None if fmt == "jsonl" else 2, default=_default)
        out.write(redact(text) + "\n")
        out.flush()
        return
    text = render_text(data)
    if text:
        out.write(redact(text) + "\n")
        out.flush()
    for warning in warnings:
        err.write(f"warning: {redact(warning)}\n")
    if error:
        rid = error.get("edh_request_id")
        err.write(f"error: {redact(error.get('message'))}" + (f" (EDH request id {rid})" if rid and rid not in
                                                               str(error.get("message")) else "") + "\n")
    err.flush()


def emit_error(exc: BaseException, fmt: str = "text", *, command: str | None = None, stage: str | None = None,
               data: Any = None, warnings: Iterable[str] = (), stream=None, err_stream=None) -> int:
    """Print an error (envelope in JSON mode, ``error: ...`` on stderr otherwise) and return its exit code."""
    info = error_info(exc, stage)
    emit(data, fmt, command=command, warnings=warnings, error=info, ok=False, stream=stream, err_stream=err_stream)
    return info["exit"]
