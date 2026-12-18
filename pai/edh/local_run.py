"""Local runs of catalog entries: ``pai edh run <entry> --local`` on this machine's GPU.

A local run starts the same image digest, command and environment as the deployed AWS Batch definition of the
entry, with rootless Podman (Docker as fallback) and the GPUs through the NVIDIA Container Toolkit's CDI
devices, through the helpers of ``pai.edh.cmd_container``. The outputs land in the run directory
(``~/pai-runs/<run-id>/``, ``edh.runs.localDir``) instead of S3.

What a local run takes, in this order:

- **Image.** The digest of the deployed definition (EDH's definition listing, ``containerProperties.image``);
  without one (not signed in to EDH, or the entry is not deployed) the catalog's image tag resolved in Amazon ECR
  with the caller's AWS credentials. The image is pulled by digest unless it is already on this machine.
- **Constants.** The deploy-time constants (Region, archives, adoption values) come from the same deployed
  definition, never from this machine's configuration, so a local run matches the cloud one. An entry that is
  deployed nowhere runs locally only when its constants need nothing from a deployment except the Region.
- **Settings and inputs.** As resolved for the cloud run; S3 inputs stay S3 URIs, ``--<input> ./dir`` mounts a
  directory read-only where the entry says (``inputs.<name>.local``) and unsets the S3 variables.
- **Outputs.** The S3 output variables are not set, so the entrypoints skip their own uploads, and the entry's
  ``backends.local.collect`` folders are bind-mounted from ``<run dir>/outputs/<n>``. Images with the run
  contract (``pai-run``) write their record into ``<run dir>/record`` (``file:///pai/run``).

The container gets, by name only (values never appear on a command line): the settings, the constants, the input
variables and ``PAI_BACKEND=local``, ``PAI_RUN_ID``, ``PAI_RUN_META``, ``PAI_EDH_PROFILE``,
``PAI_EDH_TIMEOUT_SECONDS`` and, for run-contract images, ``PAI_RUN_CONTRACT`` with a local records location and
no outputs bucket. It never gets the EDH token, AWS credentials (unless ``--aws-profile NAME``, which mounts
``~/.aws`` read-only and sets ``AWS_PROFILE``, or AWS variables passed by name), ``--privileged``, ports, or the
host's network or IPC. An entry that reads S3 (``requires_aws``, a bound S3 input, or a resolved archive
constant) needs one of those, or this machine's instance role (an EDH desktop with rootless Podman).

This module also holds the catalog runtime that ``pai edh pipeline`` shares: reading the catalog lock
(standard-library JSON only), an entry's presets, settings, rules and input bindings, run IDs, ``PAI_RUN_META``,
the owner-only local records, and finding an entry's deployed definition in EDH's listing (GET only).

Exit codes are those of ``pai.edh.output`` plus 10 (``run-failed``: the local container exited non-zero) and 130
(``interrupted``: Ctrl-C stopped the local container).
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import click

from pai.edh import cmd_container as containers
from pai.edh import output
from pai.edh.credentials import redact, redact_obj, state_dir

LOCK_SCHEMA = "pai.edh/job-catalog-lock-v1"
DEFAULT_LOCK_PATH = "edh-on-aws/catalog/catalog.lock.json"
DEFAULT_RUNS_DIR = "~/pai-runs"
RUN_RECORD_SCHEMA = "pai.edh.run/v1"
RUN_STATUS_SCHEMA = "pai.edh.run-status/v1"
CONTAINER_RECORDS = "/pai/run"                 # pai-run's local records location inside the container
LOCAL_RECORDS_URI = "file:///pai/run"
CONTAINER_AWS_DIR = "/root/.aws"
CDI_GPU_PREFIX = "nvidia.com/gpu="
RUN_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$")
ENTRY_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
DURATION_RE = re.compile(r"^([1-9][0-9]{0,5})([smh])$")
S3_RE = re.compile(r"^s3://(?P<bucket>[a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/(?P<key>\S*)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
NUMBER_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?([eE]-?[0-9]+)?$")
PLACEHOLDER_RE = re.compile(r"\{([a-z]+(?:\.[a-z0-9_]+)+)\}")
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
MAX_META_BYTES = 1024
MAX_RUNTIME_CAP_S = 86400
MIN_RUNTIME_S = 60
# Usable GPU memory as nvidia-smi reports it is a little below the card's nominal size (a 24 GB card shows about
# 22.5 GiB), and the catalog's minimums are nominal sizes: the check accepts 7 % less.
GPU_MEMORY_TOLERANCE = 0.93
PULL_SPACE_WARN_GIB = 40                        # PAI's training images are 16 to 30 GB
# Names the CLI sets itself; a deployed definition's values for them are replaced on this machine.
RUN_VARIABLES = ("PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_TIMEOUT_SECONDS", "PAI_BACKEND", "PAI_EDH_PROFILE",
                 "PAI_RUN_CONTRACT")
AWS_PASS_RE = re.compile(r"^AWS_[A-Z0-9_]{1,60}$")
ULIMIT_NAMES = ("memlock", "stack", "nofile", "core")

EXIT_RUN_FAILED = output.EXIT_RUN_FAILED
EXIT_INTERRUPTED = output.EXIT_INTERRUPTED
EXIT_NAMES = output.EXIT_NAMES

INSTALL_HINT = ("A desktop needs rootless Podman (or Docker) and the NVIDIA Container Toolkit with its CDI "
                "specification: see 'What the desktop needs' in edh-on-aws/containers/README.md, and check with "
                "`pai edh container check`.")
PULL_DENIED_MESSAGE = ("this desktop cannot pull PAI images: sign in with your own AWS identity, or ask whoever did "
                       "the one-time setup to attach the desktop ECR read policy (edh-on-aws/containers/README.md).")


# ----------------------------------------------------------------------------------------------- errors, output

class CatalogError(Exception):
    """A refusal or failure with its exit code; printed without a traceback.

    ``kind`` is the run-failed kind or the readiness state (``needs-runtime``, ``needs-gpu``), ``step`` the
    pipeline step it belongs to.
    """

    def __init__(self, code: int, message: str, hint: str | None = None, *, kind: str | None = None,
                 step: str | None = None, stage: str | None = None, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.hint = int(code), message, hint
        self.kind, self.step, self.stage, self.data = kind, step, stage, data


def as_catalog_error(exc: BaseException) -> CatalogError | None:
    """The CatalogError for a known failure of the shared modules (None: not one of ours)."""
    if isinstance(exc, CatalogError):
        return exc
    if isinstance(exc, containers.ContainerError):
        return CatalogError(exc.code, exc.message, exc.hint)
    from pai.edh import cmd_batch  # lazy: cmd_batch pulls in the client and pricing modules

    failure = cmd_batch._edh_failure(exc)
    if failure is None:
        return None
    return CatalogError(failure.exit_code, failure.message, failure.hint, stage=failure.stage)


class Out:
    """Human output (data on stdout, messages on stderr) or the pai.edh/v1 envelope."""

    def __init__(self, command: str, as_json: bool):
        self.command = command
        self.as_json = as_json
        self.streamed = False
        self.warnings: list[str] = []

    def info(self, message: str) -> None:
        if not self.as_json:
            click.echo(redact(message), err=True)

    def warn(self, message: str) -> None:
        message = redact(message)
        if message in self.warnings:
            return
        self.warnings.append(message)
        if not self.as_json:
            click.secho(f"warning: {message}", fg="yellow", err=True)

    def line(self, text: str) -> None:
        """One data line on stdout (text mode only), for example a run id that a script captures."""
        if not self.as_json:
            click.echo(redact(text))

    def emit(self, data: Any, human: Callable | None = None) -> None:
        if self.as_json:
            output.emit(data, "jsonl" if self.streamed else "json", command=self.command, warnings=self.warnings)
        elif human is not None:
            human(data)

    def event(self, data: Any) -> None:
        """One JSON Lines record (watch modes)."""
        self.streamed = True
        output.emit(data, "jsonl", command=self.command, warnings=self.warnings)
        self.warnings = []

    def fail(self, err: CatalogError) -> None:
        message = redact(err.message)
        hint = redact(err.hint) if err.hint else None
        if self.as_json:
            error = {"code": EXIT_NAMES.get(err.code, "edh-error"), "exit": err.code, "message": message}
            for key, value in (("hint", hint), ("kind", err.kind), ("step", err.step), ("stage", err.stage)):
                if value is not None:
                    error[key] = value
            output.emit(err.data, "jsonl" if self.streamed else "json", command=self.command,
                        warnings=self.warnings, error=error, ok=False)
            return
        click.secho(f"error: {message}", fg="red", err=True)
        if hint:
            click.echo(hint, err=True)


def json_mode(ctx: click.Context, flag: bool) -> bool:
    obj = ctx.find_object(dict) or {}
    return output.resolve_format(bool(flag or obj.get("json"))) == "json"


def run_body(ctx: click.Context, command: str, as_json: bool, body: Callable) -> None:
    """Run ``body(out) -> (data, human)``; known failures become exit codes, anything else propagates."""
    out = Out(command, json_mode(ctx, as_json))
    code = output.EXIT_OK
    try:
        result = body(out)
        if isinstance(result, tuple):
            data, human = result[0], result[1]
            code = result[2] if len(result) > 2 else output.EXIT_OK
            out.emit(data, human)
    except click.exceptions.Exit:
        raise
    except click.Abort:
        out.fail(CatalogError(output.EXIT_ABORTED, "aborted; nothing more was sent"))
        code = output.EXIT_ABORTED
    except KeyboardInterrupt:
        out.fail(CatalogError(EXIT_INTERRUPTED, "interrupted; nothing was cancelled"))
        code = EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - known failures become exit codes; anything else propagates
        err = as_catalog_error(exc)
        if err is None:
            raise
        out.fail(err)
        code = err.code
    ctx.exit(code)


def interactive(obj: Mapping) -> bool:
    if "tty" in obj:
        return bool(obj["tty"])
    return sys.stdin.isatty()


def confirm(out: Out, obj: Mapping, yes: bool, question: str) -> None:
    if yes:
        return
    if out.as_json or not interactive(obj):
        raise CatalogError(output.EXIT_USAGE, "confirmation needed: run interactively or pass --yes")
    if not click.confirm(question, default=False, err=True):
        raise CatalogError(output.EXIT_ABORTED, "not confirmed; nothing was started")


# ----------------------------------------------------------------------------------------------- time

def utcnow(obj: Mapping | None = None) -> datetime:
    clock = (obj or {}).get("clock")
    moment = clock() if callable(clock) else datetime.now(timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def duration_seconds(value: Any, what: str = "duration") -> int:
    """Seconds of a catalog duration (``90s``, ``30m``, ``2h``); an integer is taken as seconds."""
    if isinstance(value, bool):
        raise CatalogError(output.EXIT_USAGE, f"{what}: {value!r} is not a duration such as 90s, 30m or 2h")
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    match = DURATION_RE.match(text)
    if not match:
        raise CatalogError(output.EXIT_USAGE, f"{what}: {value!r} is not a duration such as 90s, 30m or 2h")
    return int(match.group(1)) * UNIT_SECONDS[match.group(2)]


def human_duration(seconds: Any) -> str:
    if seconds is None:
        return "?"
    seconds = int(seconds)
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


# ----------------------------------------------------------------------------------------------- the lock

def repo_root() -> Path | None:
    """The checkout root (the folder of config.json), or None outside a checkout."""
    try:
        from pai import config as pai_config  # raises FileNotFoundError outside a checkout
    except FileNotFoundError:
        return None
    return Path(pai_config.REPO_ROOT)


def _block(settings: Any, name: str) -> dict:
    """A team sub-block of the edh settings (``edh.catalog``, ``edh.runs``) with snake_case keys (``localDir`` is
    ``local_dir``); empty when it is not set. The same reading as ``pai edh run``'s."""
    value = getattr(settings, name, None) if settings is not None else None
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except ValueError:
            value = None
    if not isinstance(value, Mapping):
        return {}
    return {re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(k)).lower(): v for k, v in value.items()
            if not str(k).startswith("_")}


def lock_location(settings: Any = None, root: Path | None = None) -> Path:
    """``edh.catalog.lock`` (relative to the checkout root), else the built-in lock of the checkout."""
    root = root if root is not None else repo_root()
    configured = (os.environ.get("PAI_EDH_CATALOG_LOCK") or "").strip() or _block(settings, "catalog").get("lock")
    path = Path(os.path.expanduser(str(configured))) if configured else Path(DEFAULT_LOCK_PATH)
    if not path.is_absolute():
        if root is None:
            raise CatalogError(output.EXIT_USAGE, "cannot find the job catalog: run this inside the PAI repository "
                                                  "checkout, or set edh.catalog.lock to an absolute path")
        path = root / path
    return path


def _version_tuple(text: Any) -> tuple:
    parts = re.findall(r"\d+", str(text or ""))
    return tuple(int(p) for p in parts[:3]) or (0,)


def check_lock(lock: Any, where: str = "the catalog lock") -> dict:
    """Refuse a lock of another schema or one that needs a newer CLI (exit 2)."""
    from pai import __version__

    if not isinstance(lock, dict) or lock.get("schema") != LOCK_SCHEMA:
        raise CatalogError(output.EXIT_USAGE, f"{where} is not a {LOCK_SCHEMA} document",
                           hint="Recompile it: pai edh catalog compile")
    needed = lock.get("min_cli_version")
    if needed and _version_tuple(needed) > _version_tuple(__version__):
        raise CatalogError(output.EXIT_USAGE, f"this catalog needs pai {needed} or later (you have {__version__}): "
                                              "update your checkout.")
    if not isinstance(lock.get("entries"), dict):
        raise CatalogError(output.EXIT_USAGE, f"{where} has no entries")
    return lock


def load_lock(path: Path | str) -> dict:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise CatalogError(output.EXIT_USAGE, f"the job catalog lock {path} does not exist",
                           hint="Compile it: pai edh catalog compile (or set edh.catalog.lock)") from None
    except OSError as exc:
        raise CatalogError(output.EXIT_USAGE, f"cannot read the job catalog lock {path}: {exc.strerror}") from None
    try:
        lock = json.loads(text)
    except ValueError:
        raise CatalogError(output.EXIT_USAGE, f"the job catalog lock {path} is not valid JSON") from None
    return check_lock(lock, str(path))


def catalog_lock(obj: Mapping, settings: Any = None) -> dict:
    """The lock a command uses: one handed in by ``pai edh`` (or a test) as ctx.obj["lock"], else the file."""
    if obj.get("lock") is not None:
        return check_lock(obj["lock"])
    path = obj.get("lock_path") or lock_location(settings)
    return load_lock(path)


class Entry:
    """One compiled catalog entry of the lock (``entries.<id>``): read-only accessors."""

    def __init__(self, entry_id: str, record: Mapping):
        self.id = entry_id
        self.record = dict(record or {})
        self.compiled = dict(self.record.get("compiled") or {})
        self.docs = dict(self.record.get("docs") or {})
        self.version = self.record.get("version") or self.compiled.get("version") or 0
        self.digest = str(self.record.get("digest") or "")
        self.origin = str(self.record.get("origin") or "unknown")

    def section(self, name: str) -> dict:
        value = self.compiled.get(name)
        return value if isinstance(value, dict) else {}

    def ordered(self, name: str) -> dict:
        """A map of the compiled entry in catalog order: the lock is canonical JSON with sorted keys, so the
        compiler keeps the source order in ``order.<name>`` (the same order ``pai edh run`` uses)."""
        items = self.section(name)
        order = self.section("order").get(name)
        if not isinstance(order, list):
            return items
        ordered = {key: items[key] for key in order if key in items}
        ordered.update({key: value for key, value in items.items() if key not in ordered})
        return ordered

    def derived(self, *path: str) -> Any:
        """A value the compiler derived (``derived.<path>``), or None."""
        value: Any = self.compiled.get("derived")
        for part in path:
            value = value.get(part) if isinstance(value, dict) else None
        return value

    @property
    def short_digest(self) -> str:
        return self.digest.split(":", 1)[-1][:12]

    @property
    def marker(self) -> str:
        """The deployed marker ``PAI_CATALOG`` of this entry: ``v1/<version>/<12 hex of the digest>``."""
        return str(self.record.get("marker") or f"v1/{self.version}/{self.short_digest}")

    @property
    def title(self) -> str:
        return str(self.docs.get("title") or self.compiled.get("title") or self.id)

    @property
    def maturity(self) -> str | None:
        return self.docs.get("maturity") or self.compiled.get("maturity")

    @property
    def settings(self) -> dict:
        return self.ordered("settings")

    @property
    def presets(self) -> dict:
        return self.ordered("presets")

    @property
    def default_preset(self) -> str | None:
        name = self.compiled.get("default_preset")
        return name if name in self.presets else next(iter(self.presets), None)

    @property
    def inputs(self) -> dict:
        return self.ordered("inputs")

    @property
    def outputs(self) -> dict:
        return self.section("outputs")

    @property
    def produces(self) -> list:
        return [p for p in self.compiled.get("produces") or [] if isinstance(p, dict)]

    @property
    def produced_kinds(self) -> list:
        return [p.get("kind") for p in self.produces if p.get("kind")]

    @property
    def rules(self) -> list:
        return [r for r in self.compiled.get("rules") or [] if isinstance(r, dict)]

    @property
    def resources(self) -> dict:
        return self.section("resources")

    @property
    def gpus(self) -> int:
        try:
            return int(self.resources.get("gpus") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def image(self) -> dict:
        return self.section("image")

    @property
    def command(self) -> list:
        cmd = self.section("entrypoint").get("cmd")
        return [str(a) for a in cmd] if isinstance(cmd, list) else []

    @property
    def entrypoint_override(self) -> list | None:
        value = self.section("entrypoint").get("entrypoint")
        return [str(a) for a in value] if isinstance(value, list) and value else None

    @property
    def constants(self) -> dict:
        return {str(k): str(v) for k, v in self.ordered("constants").items()}

    @property
    def constant_groups(self) -> dict:
        return self.section("constant_groups")

    @property
    def reads_constants(self) -> list:
        return [str(n) for n in self.compiled.get("reads_constants") or []]

    @property
    def policy(self) -> dict:
        return self.section("policy")

    @property
    def limits(self) -> dict:
        return self.section("limits")

    @property
    def cap_s(self) -> int:
        derived = self.derived("runtime", "max_runtime_s")
        if isinstance(derived, int) and not isinstance(derived, bool):
            return min(derived, MAX_RUNTIME_CAP_S)
        return min(duration_seconds(self.limits.get("max_runtime") or "24h", f"{self.id} limits.max_runtime"),
                   MAX_RUNTIME_CAP_S)

    @property
    def startup_s(self) -> int:
        derived = self.derived("runtime", "startup_s")
        if isinstance(derived, int) and not isinstance(derived, bool):
            return derived
        return duration_seconds(self.limits.get("startup_allowance") or "15m", f"{self.id} startup_allowance")

    def preset_runtime_s(self, preset: str) -> int:
        derived = self.derived("presets", preset, "max_runtime_s")
        if isinstance(derived, int) and not isinstance(derived, bool):
            return derived
        value = (self.presets.get(preset) or {}).get("max_runtime")
        return duration_seconds(value, f"{self.id} preset {preset}") if value else self.cap_s

    def preset_expected_s(self, preset: str) -> int | None:
        derived = self.derived("presets", preset, "expected_s")
        if isinstance(derived, int) and not isinstance(derived, bool):
            return derived
        duration = ((self.presets.get(preset) or {}).get("expected") or {}).get("duration")
        return duration_seconds(duration, f"{self.id} preset {preset}") if duration else None

    @property
    def preferred(self) -> list:
        preferred = self.section("backends").get("preferred")
        return [str(b) for b in preferred] if isinstance(preferred, list) else ["batch", "eks"]

    def backend(self, name: str) -> dict | None:
        """The entry's ``backends.<name>`` block, or None when the entry declares none (``false`` included).

        For ``local`` a block with ``supported: false`` counts as none.
        """
        value = self.section("backends").get(name)
        if not isinstance(value, dict):
            return None
        if name == "local" and value.get("supported") is False:
            return None
        return value

    def setting_flag(self, key: str) -> str:
        spec = self.settings.get(key) or {}
        return str(spec.get("flag") or "--" + key.replace("_", "-"))

    def input_flag(self, key: str) -> str:
        spec = self.inputs.get(key) or {}
        return str(spec.get("flag") or "--" + key.replace("_", "-"))


def find_entry(lock: Mapping, entry_id: str) -> Entry:
    entries = lock.get("entries") or {}
    record = entries.get(entry_id)
    if not isinstance(record, dict):
        close = difflib.get_close_matches(str(entry_id), list(entries), n=1)
        hint = f"Did you mean {close[0]}? " if close else ""
        raise CatalogError(output.EXIT_USAGE, f"unknown catalog entry {entry_id!r}",
                           hint=f"{hint}List the entries: pai edh catalog")
    return Entry(entry_id, record)


# ----------------------------------------------------------------------------------------------- settings

def _secret_like(value: str) -> bool:
    from pai.edh import cmd_batch

    return bool(cmd_batch._SECRET_VALUE.search(value)) or containers.looks_secret(value)


def _bool_value(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def render_setting(entry_id: str, key: str, spec: Mapping, value: Any, flag: str | None = None) -> str:
    """The environment string of one setting value, checked against its catalog type (exit 2 otherwise)."""
    flag = flag or "--" + key.replace("_", "-")
    kind = spec.get("type", "string")
    secret = isinstance(value, str) and _secret_like(value)

    def bad(reason: str) -> CatalogError:
        # A value that looks like a credential is never echoed back.
        return CatalogError(output.EXIT_USAGE, f"{flag}: {reason}" if secret else f"{flag} {value!r}: {reason}")

    if isinstance(value, (dict, list)) or value is None:
        raise bad("expected a single value")
    if secret and kind not in ("boolean", "integer", "number", "duration", "enum"):
        raise CatalogError(output.EXIT_USAGE, f"{flag}: the value looks like a secret. Settings are visible in "
                                              "EDH's logs, in the job and in the run record",
                           hint="Secrets reach a job only as a Secrets Manager reference that the PAI administrator "
                                "configures (catalog_secrets).")
    if kind == "boolean":
        parsed = _bool_value(value)
        if parsed is None:
            raise bad("expected true or false")
        return ("true" if parsed else "false") if spec.get("format") == "truefalse" else ("1" if parsed else "0")
    if isinstance(value, bool):
        raise bad(f"expected a {kind}, not a boolean")
    text = str(value).strip() if kind != "string" else str(value)
    if "\n" in text or "\r" in text or "\0" in text:
        raise bad("the value must be a single line")
    if kind == "integer":
        if not re.match(r"^-?[0-9]+$", text):
            raise bad("expected an integer")
        number = int(text)
        if spec.get("min") is not None and number < int(spec["min"]):
            raise bad(f"must be at least {spec['min']}")
        if spec.get("max") is not None and number > int(spec["max"]):
            raise bad(f"must be at most {spec['max']}")
        return str(number)
    if kind == "number":
        if not NUMBER_RE.match(text):
            raise bad("expected a decimal number")
        try:
            number = Decimal(text)
            low = Decimal(str(spec["min"])) if spec.get("min") is not None else None
            high = Decimal(str(spec["max"])) if spec.get("max") is not None else None
        except InvalidOperation:
            raise bad("expected a decimal number") from None
        if low is not None and number < low:
            raise bad(f"must be at least {spec['min']}")
        if high is not None and number > high:
            raise bad(f"must be at most {spec['max']}")
        return text
    if kind == "duration":
        seconds = duration_seconds(text, flag)
        if spec.get("min") is not None and seconds < duration_seconds(spec["min"], flag):
            raise bad(f"must be at least {spec['min']}")
        if spec.get("max") is not None and seconds > duration_seconds(spec["max"], flag):
            raise bad(f"must be at most {spec['max']}")
        return str(seconds)
    if kind == "enum":
        choices = [str(c) for c in spec.get("choices") or []]
        if text not in choices:
            raise bad(f"must be one of {', '.join(choices)}")
        return text
    if kind in ("s3-uri", "s3-prefix"):
        match = S3_RE.match(text)
        if not match:
            raise bad("expected s3://<bucket>/<key>")
        if kind == "s3-prefix" and not text.endswith("/"):
            raise bad("an S3 prefix ends with /")
        if kind == "s3-uri" and (not match.group("key") or text.endswith("/")):
            raise bad("expected the URI of one object, not a prefix")
        return text
    if kind == "sha256":
        if not SHA256_RE.match(text):
            raise bad("expected 64 lowercase hexadecimal characters")
        return text
    limit = int(spec.get("max_length") or 2048)
    if len(text) > limit:
        raise bad(f"longer than {limit} characters")
    if spec.get("pattern") and not re.search(str(spec["pattern"]), text):
        raise bad(f"does not match {spec['pattern']}")
    return text


def parse_set_pairs(pairs: Iterable[str], what: str = "--set") -> dict:
    """``KEY=VALUE`` items into a dict (exit 2 for a malformed or repeated key)."""
    values: dict = {}
    for pair in pairs or ():
        key, sep, value = str(pair).partition("=")
        key = key.strip()
        if not sep or not key:
            raise CatalogError(output.EXIT_USAGE, f"{what} {pair!r}: use KEY=VALUE")
        if key in values:
            raise CatalogError(output.EXIT_USAGE, f"{what} {key} is given twice")
        values[key] = value
    return values


def split_set_pairs(entry: Entry, pairs: Iterable[str]) -> tuple:
    """``--set KEY=VALUE`` items as (settings, inputs) by catalog key, as ``pai edh run`` reads them."""
    settings_, inputs_ = {}, {}
    for key, value in parse_set_pairs(pairs).items():
        if key in entry.inputs and key not in entry.settings:
            inputs_[key] = value
        else:
            settings_[key] = value  # unknown keys are refused by resolve_settings, with a suggestion
    return settings_, inputs_


def resolve_settings(entry: Entry, preset: str | None, overrides: Mapping | None = None,
                     flags: Mapping | None = None) -> tuple:
    """(preset name, {setting key: environment string} in catalog order): defaults, then the preset, then
    ``overrides`` (``--set``, a pipeline step's ``set``), then ``flags`` (typed flags win)."""
    presets = entry.presets
    name = preset or entry.default_preset
    if not name or name not in presets:
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} has no preset {name!r} "
                                              f"(presets: {', '.join(presets) or 'none'})")
    specs = entry.settings
    merged: dict = {}
    for source in (overrides or {}), (flags or {}):
        for key, value in source.items():
            if key not in specs:
                close = difflib.get_close_matches(str(key), list(specs), n=1)
                hint = f"Did you mean {close[0]}? " if close else ""
                raise CatalogError(output.EXIT_USAGE, f"{entry.id} has no setting {key!r}",
                                   hint=f"{hint}Settings: {', '.join(specs) or 'none'}")
            merged[key] = value
    raw: dict = {}
    for key, spec in specs.items():
        if isinstance(spec, dict) and spec.get("default") is not None:
            raw[key] = spec["default"]
    raw.update((presets[name] or {}).get("settings") or {})
    raw.update(merged)
    values, missing = {}, []
    for key, spec in specs.items():
        spec = spec if isinstance(spec, dict) else {}
        value = raw.get(key)
        if value is None or (isinstance(value, str) and value == ""):
            if spec.get("required"):
                missing.append(entry.setting_flag(key))
            continue
        values[key] = render_setting(entry.id, key, spec, value, entry.setting_flag(key))
    if missing:
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} needs a value for {', '.join(missing)}")
    return name, values


def _is_set(spec: Mapping, rendered: str | None) -> bool:
    if rendered in (None, ""):
        return False
    if spec.get("type") == "boolean":
        return rendered in ("1", "true")
    return True


def check_rules(entry: Entry, values: Mapping, gpus: int | None = None) -> None:
    """The entry's rules (closed vocabulary) against the actual values; exit 2 with the rule's message."""
    gpus = entry.gpus if gpus is None else gpus
    specs = entry.settings
    for rule in entry.rules:
        kind = rule.get("rule")
        message = rule.get("message")
        if kind == "divisible":
            key, by = rule.get("setting"), rule.get("by")
            if key not in values:
                continue
            divisor = gpus if by == "gpus" else (int(values[by]) if by in values else None)
            if divisor and int(values[key]) % int(divisor):
                raise CatalogError(output.EXIT_USAGE, message or f"{entry.setting_flag(key)} must be divisible by "
                                                                 f"{'the GPU count' if by == 'gpus' else by}")
        elif kind in ("all-or-none", "at-most-one", "at-least-one"):
            keys = [k for k in rule.get("settings") or [] if k in specs]
            count = sum(1 for k in keys if _is_set(specs.get(k) or {}, values.get(k)))
            broken = ((kind == "all-or-none" and count not in (0, len(keys))) or
                      (kind == "at-most-one" and count > 1) or (kind == "at-least-one" and count == 0))
            if broken:
                flags = ", ".join(entry.setting_flag(k) for k in keys)
                raise CatalogError(output.EXIT_USAGE, message or f"{kind.replace('-', ' ')} of {flags}")
        elif kind == "requires-gpus":
            key = rule.get("setting")
            if key in values:
                spec = specs.get(key) or {}
                wanted = render_setting(entry.id, key, spec, rule.get("equals"), entry.setting_flag(key))
                if values[key] == wanted and gpus < int(rule.get("min") or 1):
                    raise CatalogError(output.EXIT_USAGE, message or f"{entry.setting_flag(key)} needs "
                                                                     f"{rule.get('min')} GPUs")


def resolve_max_runtime(entry: Entry, preset: str, requested: Any = None, allow_long: bool = False,
                        flag: str = "--max-runtime") -> int:
    """The run's max runtime in seconds: the preset's, or ``requested`` within the preset (or, with
    ``allow_long``, within the entry's limit; never above 24 h)."""
    preset_s = entry.preset_runtime_s(preset)
    cap = entry.cap_s
    if requested in (None, ""):
        return min(preset_s, cap)
    seconds = duration_seconds(requested, flag)
    if seconds < MIN_RUNTIME_S:
        raise CatalogError(output.EXIT_USAGE, f"{flag} must be at least {MIN_RUNTIME_S} seconds")
    if seconds > cap:
        raise CatalogError(output.EXIT_USAGE, f"{flag} {human_duration(seconds)} is above the limit of {entry.id} "
                                              f"({human_duration(cap)})")
    if seconds > preset_s and not allow_long:
        raise CatalogError(output.EXIT_USAGE, f"{flag} {human_duration(seconds)} is above the {preset} preset's "
                                              f"{human_duration(preset_s)}; add --allow-long (at most "
                                              f"{human_duration(cap)})")
    return seconds


# ----------------------------------------------------------------------------------------------- inputs

@dataclass
class InputBinding:
    """The value of one input: an S3 URI (cloud and local runs) or a local directory (local runs only)."""

    key: str
    uri: str | None = None
    local_dir: str | None = None
    from_run: str | None = None
    from_step: str | None = None
    from_entry: str | None = None
    kind: str | None = None

    def view(self) -> dict:
        return {"uri": self.uri, "local_dir": self.local_dir, "from_run": self.from_run, "from_step": self.from_step,
                "kind": self.kind}


def split_s3(uri: str) -> tuple:
    match = S3_RE.match(uri or "")
    if not match:
        raise CatalogError(output.EXIT_USAGE, f"{uri!r} is not an S3 URI (s3://<bucket>/<key>)")
    return match.group("bucket"), match.group("key")


def producer_prefix(bucket: str, producer_entry: str, run_id: str) -> str:
    """The deterministic outputs prefix of a run: ``s3://<outputs-bucket>/edh-runs/<entry>/<run-id>/``."""
    return f"s3://{bucket}/edh-runs/{producer_entry}/{run_id}/"


def bind_uri(entry: Entry, key: str, uri: str, **origin) -> InputBinding:
    """An S3 URI for input ``key``, checked against the input's format (a prefix gets its trailing /)."""
    spec = entry.inputs.get(key)
    if not isinstance(spec, dict):
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} has no input {key!r} "
                                              f"(inputs: {', '.join(entry.inputs) or 'none'})")
    flag = entry.input_flag(key)
    text = str(uri).strip()
    if not S3_RE.match(text):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {uri!r}: expected s3://<bucket>/<key>")
    fmt = spec.get("format")
    if fmt in ("s3-prefix", "bucket-prefix") and not text.endswith("/"):
        text += "/"
    if fmt == "s3-uri" and text.endswith("/"):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {uri!r}: expected the URI of one object, not a prefix")
    if _secret_like(text):
        raise CatalogError(output.EXIT_USAGE, f"{flag}: the value looks like a secret")
    return InputBinding(key=key, uri=text, **origin)


def bind_local_dir(entry: Entry, key: str, path: str) -> InputBinding:
    """A local directory for input ``key`` of a local run (the entry must declare where it is mounted)."""
    spec = entry.inputs.get(key)
    flag = entry.input_flag(key)
    if not isinstance(spec, dict):
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} has no input {key!r}")
    local = spec.get("local")
    if not isinstance(local, dict) or not local.get("mount"):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {path}: {entry.id} cannot read this input from a local "
                                              "directory; pass an S3 URI")
    real = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(real):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {path}: not a directory")
    if containers.host_mount_problem(real):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {path}: mounting it would give the container the host system "
                                              "or a container runtime")
    return InputBinding(key=key, local_dir=real)


def input_env(entry: Entry, binding: InputBinding) -> list:
    """The (name, value) pairs that carry one bound input."""
    spec = entry.inputs.get(binding.key) or {}
    if binding.local_dir is not None:
        local = spec.get("local") or {}
        return [(local["env"], local["mount"])] if local.get("env") else []
    if spec.get("format") == "bucket-prefix":
        bucket, key = split_s3(binding.uri)
        return [(spec["env_bucket"], bucket), (spec["env_prefix"], key)]
    return [(spec["env"], binding.uri)]


def check_same_bucket(entry: Entry, inputs: Mapping, outputs_bucket: str | None, out: Out | None = None) -> None:
    """The ``same-bucket`` rule: those inputs must be in the outputs bucket of the run (exit 2 otherwise)."""
    for rule in entry.rules:
        if rule.get("rule") != "same-bucket":
            continue
        binding = inputs.get(rule.get("input"))
        if binding is None or binding.uri is None:
            continue
        bucket, _ = split_s3(binding.uri)
        if outputs_bucket is None:
            if out is not None:
                out.warn(f"cannot check that {entry.input_flag(binding.key)} is in the outputs bucket (unknown here); "
                         "the job refuses another bucket")
            continue
        if bucket != outputs_bucket:
            raise CatalogError(output.EXIT_USAGE, rule.get("message") or f"{entry.input_flag(binding.key)} must be "
                                                                         "in the outputs bucket")


def producer_attributes(producer: Entry, kind: str, values: Mapping) -> dict:
    """The attributes a producer run declares for ``kind``, rendered from its settings (``{settings.<key>}``)."""
    for produced in producer.produces:
        if produced.get("kind") != kind:
            continue
        rendered = {}
        for name, template in (produced.get("attributes") or {}).items():
            text = str(template)
            missing = False

            def setting(match):
                nonlocal missing
                key = match.group(1)
                if key not in values:
                    missing = True
                    return ""
                return str(values[key])

            text = re.sub(r"\{settings\.([a-z][a-z0-9_]*)\}", setting, text)
            if not missing:
                rendered[name] = text
        return rendered
    return {}


def check_requirements(entry: Entry, key: str, attributes: Mapping, producer_label: str, out: Out) -> None:
    """An input's ``require`` list against a producer's attributes; an unreadable attribute is a warning."""
    spec = entry.inputs.get(key) or {}
    flag = entry.input_flag(key)
    for req in spec.get("require") or []:
        name = req.get("attribute")
        severity = req.get("severity") or "error"
        if name not in attributes:
            out.warn(f"{flag}: cannot read {name} of {producer_label}; the job checks it again")
            continue
        actual = str(attributes[name])
        if "equals" in req:
            ok, wanted = actual == str(req["equals"]), str(req["equals"])
        else:
            ok, wanted = bool(re.search(str(req.get("matches") or ""), actual)), f"a match of {req.get('matches')}"
        if ok:
            continue
        message = f"{flag} expects {name} {wanted}; {producer_label} has {name} {actual}."
        if severity == "warning":
            out.warn(message)
        else:
            raise CatalogError(output.EXIT_USAGE, message)


# ----------------------------------------------------------------------------------------------- run ids, meta

def new_run_id(entry_id: str, now: datetime, taken: Callable[[str], bool] | None = None) -> str:
    """``<entry>-<yymmdd>-<hhmmss>-<4 hex>`` in UTC (at most 51 characters); regenerated on a clash."""
    taken = taken or local_run_exists
    for _ in range(64):
        run_id = f"{entry_id}-{now.strftime('%y%m%d')}-{now.strftime('%H%M%S')}-{secrets.token_hex(2)}"
        if not taken(run_id):
            return run_id
    raise CatalogError(output.EXIT_CONFLICT, f"cannot find a free run id for {entry_id}")


def check_run_id(run_id: str, flag: str = "--name") -> str:
    if not RUN_ID_RE.match(run_id or ""):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {run_id!r}: lowercase letters, digits and '-', starting and "
                                              "ending with a letter or digit, at most 51 characters")
    return run_id


def git_state(root: Path | None, runner: Callable = subprocess.run, which: Callable = shutil.which) -> tuple:
    """(first 12 hex of HEAD, dirty) of the checkout, or (None, None) without git."""
    if root is None or not which("git"):
        return None, None
    try:
        head = runner(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        if head.returncode != 0 or not re.match(r"^[0-9a-f]{40}", (head.stdout or "").strip()):
            return None, None
        status = runner(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
                        capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    dirty = bool((status.stdout or "").strip()) if status.returncode == 0 else None
    return head.stdout.strip()[:12], dirty


def run_meta(*, preset: str | None, parents: Sequence = (), pipeline: str | None = None, step: str | None = None,
             label: str | None = None, user: str | None = None, submitted: str | None = None,
             git: tuple = (None, None)) -> dict:
    from pai import __version__

    return {"v": 1, "cli": __version__, "git": git[0], "dirty": git[1], "preset": preset, "parents": list(parents),
            "pipeline": pipeline, "step": step, "label": label, "by": user, "submitted": submitted}


def meta_json(meta: Mapping) -> str:
    """``PAI_RUN_META`` as compact JSON of at most 1024 bytes (long parent lists are shortened; the pipeline
    record keeps them all)."""
    meta = dict(meta)
    parents = list(meta.get("parents") or [])
    while True:
        meta["parents"] = parents
        text = json.dumps(meta, separators=(",", ":"))
        if len(text.encode("utf-8")) <= MAX_META_BYTES or not parents:
            break
        parents = parents[:-1]
    if len(text.encode("utf-8")) > MAX_META_BYTES:
        raise CatalogError(output.EXIT_USAGE, "the run metadata is too long: shorten --label")
    return text


def check_label(label: str | None) -> str | None:
    if label is None:
        return None
    label = " ".join(str(label).split())
    if len(label) > 40:
        raise CatalogError(output.EXIT_USAGE, "--label is at most 40 characters")
    if _secret_like(label):
        raise CatalogError(output.EXIT_USAGE, "--label looks like a secret; labels are stored in the run record")
    return label or None


# ----------------------------------------------------------------------------------------------- local records

def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (0700) or check that it belongs to this user and is not a symlink; tighten its mode."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise CatalogError(output.EXIT_USAGE, f"{path} must be a directory, not a link")
    if info.st_uid != os.getuid():
        raise CatalogError(output.EXIT_USAGE, f"{path} belongs to another user; refusing to use it")
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def write_private_json(path: Path, data: Any) -> Path:
    """Write ``data`` atomically into an owner-only file (0600) in an owner-only directory (0700)."""
    path = Path(path)
    ensure_private_dir(path.parent)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(redact_obj(json.loads(json.dumps(data, default=str))), handle, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_private_json(path: Path) -> dict:
    """Read an owner-only JSON record; refuse links and files of other users."""
    path = Path(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise CatalogError(output.EXIT_NOT_FOUND, f"{path} does not exist") from None
    if not stat.S_ISREG(info.st_mode):
        raise CatalogError(output.EXIT_USAGE, f"{path} is not a regular file")
    if info.st_uid != os.getuid():
        raise CatalogError(output.EXIT_USAGE, f"{path} belongs to another user; refusing to read it")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CatalogError(output.EXIT_USAGE, f"{path} is not a readable record") from None
    if not isinstance(data, dict):
        raise CatalogError(output.EXIT_USAGE, f"{path} is not a record")
    return data


def runs_state_dir() -> Path:
    return state_dir() / "runs"


def local_record_path(run_id: str) -> Path:
    return runs_state_dir() / f"{check_run_id(run_id, 'run id')}.json"


def local_run_exists(run_id: str) -> bool:
    return (runs_state_dir() / f"{run_id}.json").exists()


def run_record(request: "RunRequest", *, backend: dict, image: dict | None, request_form: Any, tool: str,
               user: str | None, cluster_id: str | None, job_id: str | None = None, price: dict | None = None,
               outputs: dict | None = None, attempts: int = 1, created_at: str | None = None) -> dict:
    """A ``pai.edh.run/v1`` record of a submitted or started run (the CLI's local copy)."""
    meta = request.meta
    return {
        "schema": RUN_RECORD_SCHEMA,
        "run_id": request.run_id,
        "label": request.label,
        "entry": {"id": request.entry.id, "version": request.entry.version,
                  "digest": request.entry.short_digest, "origin": request.entry.origin},
        "preset": request.preset,
        "settings": dict(request.settings),
        "inputs": {k: {"uri": b.uri if b.uri is not None else (f"file://{b.local_dir}" if b.local_dir else None),
                       "from_run": b.from_run, "kind": b.kind} for k, b in request.inputs.items()},
        "parents": list(meta.get("parents") or []),
        "rerun_of": None,
        "pipeline": ({"run_id": meta.get("pipeline"), "step": meta.get("step")} if meta.get("pipeline") else None),
        "backend": backend,
        "image": image or {},
        "request": request_form,
        "limits": {"max_runtime_s": request.max_runtime_s, "attempts": attempts},
        "owner": {"user": user, "verified": False, "source": "claimed" if tool != "local" else "local"},
        "edh": {"cluster_id": cluster_id, "job_id": job_id, "k8s_job": None},
        "source": {"tool": tool, "cli_version": meta.get("cli"), "git_commit": meta.get("git"),
                   "dirty": meta.get("dirty")},
        "price": price or {"hourly": None, "currency": "USD", "source": "unknown", "instance_type": None,
                           "expected": None, "cap": None},
        "outputs": outputs or {},
        "created_at": created_at or meta.get("submitted"),
    }


# ----------------------------------------------------------------------------------------------- requests

@dataclass
class RunRequest:
    """Everything a backend needs to start one run of an entry: resolved and checked, no network involved."""

    entry: Entry
    run_id: str
    preset: str
    settings: dict
    inputs: dict
    max_runtime_s: int
    meta: dict
    label: str | None = None

    def settings_env(self) -> list:
        """Every resolved setting as (NAME, value), in catalog order."""
        specs = self.entry.settings
        return [(specs[k]["env"], v) for k, v in self.settings.items() if isinstance(specs.get(k), dict)]

    def inputs_env(self) -> list:
        pairs = []
        for key in self.entry.inputs:
            if key in self.inputs:
                pairs += input_env(self.entry, self.inputs[key])
        return pairs

    def run_env(self, meta_text: str | None = None) -> list:
        """``PAI_RUN_ID``, ``PAI_RUN_META`` and ``PAI_EDH_TIMEOUT_SECONDS``, then the settings and the inputs: the
        order of the EDH form's ``envVars``."""
        return ([("PAI_RUN_ID", self.run_id), ("PAI_RUN_META", meta_text or meta_json(self.meta)),
                 ("PAI_EDH_TIMEOUT_SECONDS", str(self.max_runtime_s))] + self.settings_env() + self.inputs_env())


# ----------------------------------------------------------------------------------------------- definitions

def definition_tags(definition: Mapping) -> dict:
    tags = definition.get("tags")
    return tags if isinstance(tags, dict) else {}


def definition_env(definition: Mapping) -> dict:
    """The definition's environment as an ordered {name: value}."""
    container = definition.get("containerProperties") or {}
    env = {}
    for item in container.get("environment") or []:
        if isinstance(item, dict) and item.get("name"):
            env[str(item["name"])] = str(item.get("value") if item.get("value") is not None else "")
    return env


def definition_contract(definition: Mapping | None) -> dict | None:
    """The definition's ``PAI_RUN_CONTRACT`` (contract v1), or None (no run contract: legacy mode)."""
    if not definition:
        return None
    text = definition_env(definition).get("PAI_RUN_CONTRACT")
    if not text:
        return None
    try:
        contract = json.loads(text)
    except ValueError:
        return None
    return contract if isinstance(contract, dict) and contract.get("v") == 1 else None


def definition_image(definition: Mapping | None) -> str | None:
    image = ((definition or {}).get("containerProperties") or {}).get("image")
    return str(image) if image else None


def entry_definitions(definitions: Iterable, entry_id: str) -> list:
    """The visible ACTIVE revisions of the entry's front-door definition (tags ``pai:workload`` and
    ``pai:protected``)."""
    found = []
    for item in definitions or []:
        if not isinstance(item, dict):
            continue
        tags = definition_tags(item)
        if (tags.get("pai:workload") == entry_id and str(tags.get("pai:protected", "")).lower() == "true"
                and item.get("status", "ACTIVE") == "ACTIVE" and isinstance(item.get("revision"), int)):
            found.append(item)
    return found


def pick_definition(definitions: Iterable, entry_id: str, name_prefix: str | None = None) -> dict | None:
    """The latest ACTIVE revision of the entry's definition, or None when it is not deployed."""
    found = entry_definitions(definitions, entry_id)
    if not found:
        return None
    names = sorted({str(d.get("jobDefinitionName")) for d in found})
    if len(names) > 1:
        preferred = [n for n in names if name_prefix and n == f"{name_prefix}{entry_id}"]
        preferred = preferred or [n for n in names if n.endswith(f"-{entry_id}")]
        if len(preferred) != 1:
            raise CatalogError(output.EXIT_USAGE, f"several definitions serve {entry_id} ({', '.join(names)})",
                               hint="Set edh.batch.namePrefix to the deployment's prefix (for example pai-<env>-).")
        names = preferred
    revisions = [d for d in found if d.get("jobDefinitionName") == names[0]]
    return max(revisions, key=lambda d: d["revision"])


def team_outputs_bucket(settings: Any) -> str | None:
    """``edh.runs.outputsBucket`` (written by ``pai edh init``), or None."""
    value = _block(settings, "runs").get("outputs_bucket")
    return str(value) if value else None


def outputs_bucket(definition: Mapping | None, definitions: Iterable = (), settings: Any = None) -> str | None:
    """The outputs bucket of a deployment: the definition's run contract, the team configuration, or the run
    contract of any other visible definition."""
    contract = definition_contract(definition)
    bucket = ((contract or {}).get("outputs") or {}).get("bucket")
    if bucket:
        return str(bucket)
    bucket = team_outputs_bucket(settings)
    if bucket:
        return bucket
    for other in definitions or []:
        bucket = ((definition_contract(other) or {}).get("outputs") or {}).get("bucket")
        if bucket:
            return str(bucket)
    return None


def visible_definitions(client) -> list:
    from pai.edh import cmd_batch

    return cmd_batch.visible_definitions(client)


# ----------------------------------------------------------------------------------------------- the machine

@dataclass
class Machine:
    """What a local run needs from its surroundings; tests hand in fakes through ctx.obj."""

    environ: Mapping
    which: Callable = shutil.which
    runner: Callable = subprocess.run
    popen: Callable = subprocess.Popen
    cdi_dirs: Sequence = containers.CDI_SPEC_DIRS
    aws: Any = None              # a boto3-like session (or a factory(profile, region)); None: boto3 itself
    uid: int = field(default_factory=os.getuid)
    disk_free: Callable = None   # path -> free bytes
    getrlimit: Callable = None   # ulimit name -> (soft, hard); -1 means unlimited
    home: Path | None = None

    @classmethod
    def from_obj(cls, obj: Mapping) -> "Machine":
        obj = obj or {}
        environ = obj.get("environ") if obj.get("environ") is not None else os.environ
        return cls(environ=environ, which=obj.get("which") or shutil.which, runner=obj.get("runner") or subprocess.run,
                   popen=obj.get("popen") or subprocess.Popen, cdi_dirs=obj.get("cdi_dirs") or containers.CDI_SPEC_DIRS,
                   aws=obj.get("aws_session"), uid=obj["uid"] if obj.get("uid") is not None else os.getuid(),
                   disk_free=obj.get("disk_free") or _disk_free, getrlimit=obj.get("getrlimit") or _getrlimit,
                   home=Path(obj["home"]) if obj.get("home") else None)

    def home_dir(self) -> Path:
        if self.home is not None:
            return self.home
        return Path(str(self.environ.get("HOME") or Path.home()))

    def session(self, profile: str | None = None, region: str | None = None):
        """An AWS session with the caller's credentials (``profile`` if given), or None without boto3."""
        if self.aws is not None:
            return self.aws(profile, region) if callable(self.aws) and not hasattr(self.aws, "client") else self.aws
        try:
            import boto3  # lazy: keeps `pai --help` fast
        except ImportError:
            return None
        try:
            return boto3.session.Session(profile_name=profile or None, region_name=region)
        except Exception as exc:  # noqa: BLE001 - botocore's ProfileNotFound
            raise CatalogError(output.EXIT_USAGE, f"cannot open the AWS profile {profile!r}: {type(exc).__name__}") \
                from None


def _disk_free(path: str) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _getrlimit(name: str) -> tuple | None:
    try:
        import resource
    except ImportError:  # not on POSIX
        return None
    which = getattr(resource, f"RLIMIT_{name.upper()}", None)
    if which is None:
        return None
    soft, hard = resource.getrlimit(which)
    unlimited = resource.RLIM_INFINITY
    return (-1 if soft == unlimited else soft, -1 if hard == unlimited else hard)


@dataclass
class LocalOptions:
    """The ``--local`` options of ``pai edh run`` (and the local steps of a pipeline)."""

    gpus: int | None = None
    mount_source: bool = False
    aws_profile: str | None = None
    out: str | None = None
    runtime: str | None = None
    limit_resources: bool = False
    env_names: tuple = ()        # AWS_* variables passed into the container by name


@dataclass
class LocalPlan:
    """The exact local run: the runtime argv (names only) and the values it passes by name."""

    request: RunRequest
    runtime: containers.Runtime
    image: str
    image_source: str
    contract: str
    devices: list
    argv: list
    env: dict
    passed_names: list
    run_dir: Path
    mounts: list
    collect: list
    needs_aws: bool
    aws: str | None
    pull: bool
    pull_ref: Any
    warnings: list
    gpus: int

    def view(self) -> dict:
        return {"run_id": self.request.run_id, "entry": self.request.entry.id, "preset": self.request.preset,
                "runtime": self.runtime.name, "image": self.image, "image_source": self.image_source,
                "contract": self.contract, "gpus": self.gpus, "devices": list(self.devices), "argv": list(self.argv),
                "env": dict(self.env), "env_names": sorted(self.env), "run_dir": str(self.run_dir),
                "collect": list(self.collect), "needs_aws": self.needs_aws, "aws": self.aws, "pull": self.pull,
                "max_runtime_s": self.request.max_runtime_s}


# ----------------------------------------------------------------------------------------------- local checks

def choose_devices(entry: Entry, wanted: int, count: int, devices: set, warnings: list) -> list:
    """The CDI devices for ``wanted`` GPUs: per-GPU devices, or ``nvidia.com/gpu=all`` for all of them."""
    if wanted <= 0:
        return []
    gpu_devices = {d for d in devices if d.startswith(CDI_GPU_PREFIX)}
    if count <= 0 or not gpu_devices:
        raise CatalogError(output.EXIT_USAGE, "no NVIDIA GPU visible through CDI: run pai edh container check",
                           hint=containers.CDI_HINT, kind="needs-gpu")
    if wanted > count:
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} needs {wanted} GPUs; this machine has {count}",
                           kind="needs-gpu")
    if wanted == count and containers.CDI_GPU_ALL in gpu_devices:
        return [containers.CDI_GPU_ALL]
    indexed = [f"{CDI_GPU_PREFIX}{i}" for i in range(wanted)]
    if all(d in gpu_devices for d in indexed):
        return indexed
    if containers.CDI_GPU_ALL in gpu_devices:
        warnings.append(f"the CDI specification has no per-GPU devices: the container gets all {count} GPUs")
        return [containers.CDI_GPU_ALL]
    raise CatalogError(output.EXIT_USAGE, "the CDI specification has no usable GPU devices",
                       hint=containers.CDI_HINT, kind="needs-gpu")


def gpu_memory_mib(machine: Machine) -> list | None:
    """Total memory of each GPU in MiB (nvidia-smi), or None when it cannot be read."""
    smi = machine.which("nvidia-smi", path=machine.environ.get("PATH"))
    if not smi:
        return None
    try:
        out = machine.runner([smi, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    sizes = []
    for line in (out.stdout or "").splitlines():
        try:
            sizes.append(int(float(line.strip())))
        except ValueError:
            continue
    return sizes or None


def check_gpu_memory(entry: Entry, local: Mapping, wanted: int, machine: Machine, warnings: list) -> None:
    minimum = local.get("min_gpu_memory_gib") or entry.resources.get("gpu_memory_min_gib")
    if not minimum or wanted <= 0:
        return
    sizes = gpu_memory_mib(machine)
    if not sizes:
        warnings.append("could not read the GPU memory (nvidia-smi); the run may not fit")
        return
    smallest = min(sizes[:wanted]) if len(sizes) >= wanted else min(sizes)
    if smallest < int(minimum) * 1024 * GPU_MEMORY_TOLERANCE:
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} needs at least {minimum} GiB of GPU memory; this machine "
                                              f"has {smallest / 1024:.0f} GiB.", kind="needs-gpu")


def ulimit_items(entry: Entry, runtime: containers.Runtime, machine: Machine, warnings: list) -> list:
    """``--ulimit name=soft:hard`` values; rootless Podman cannot raise a limit above the caller's own hard
    limit, so such a ulimit is left out with a warning."""
    items = []
    for limit in entry.resources.get("ulimits") or []:
        name = str(limit.get("name") or "")
        if name not in ULIMIT_NAMES:
            continue
        soft, hard = int(limit.get("soft", -1)), int(limit.get("hard", -1))
        if runtime.name == "podman" and machine.uid != 0 and machine.getrlimit is not None:
            current = machine.getrlimit(name)
            if current is not None:
                current_hard = current[1]
                too_high = current_hard != -1 and (hard == -1 or hard > current_hard)
                if too_high:
                    warnings.append(f"rootless Podman cannot raise the {name} limit above your own hard limit "
                                    f"({current_hard}): running without --ulimit {name}={soft}:{hard}")
                    continue
        items.append(f"{name}={soft}:{hard}")
    return items


def runtime_storage(runtime: containers.Runtime, machine: Machine) -> str | None:
    """Where the runtime keeps its images (for the free-space check before a pull)."""
    fmt = "{{.Store.GraphRoot}}" if runtime.name == "podman" else "{{.DockerRootDir}}"
    try:
        out = machine.runner([runtime.path, "info", "--format", fmt], capture_output=True, text=True,
                             env=containers.runtime_env(machine.environ), timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    path = (out.stdout or "").strip() if out.returncode == 0 else ""
    return path if path.startswith("/") else None


def _project_prefix(settings: Any) -> str:
    value = _block(settings, "catalog").get("project")
    return str(value) if value and containers.PREFIX_RE.match(str(value)) else containers.DEFAULT_PREFIX


def _newest_tag(ecr, repository: str, pattern: str) -> str | None:
    rx = re.compile(pattern)
    best = None
    token = None
    while True:
        kwargs = {"repositoryName": repository, "filter": {"tagStatus": "TAGGED"}}
        if token:
            kwargs["nextToken"] = token
        reply = ecr.describe_images(**kwargs)
        for image in reply.get("imageDetails") or []:
            pushed = image.get("imagePushedAt")
            moment = pushed.timestamp() if hasattr(pushed, "timestamp") else float(pushed or 0)
            for tag in image.get("imageTags") or []:
                if rx.search(tag) and (best is None or moment > best[0]):
                    best = (moment, tag)
        token = reply.get("nextToken")
        if not token:
            return best[1] if best else None


def catalog_image(entry: Entry, lock: Mapping, settings: Any, ecr, source: str | None) -> str:
    """The digest reference of the entry's catalog image tag in this account's ECR (no deployment)."""
    key = entry.image.get("key")
    spec = (lock.get("images") or {}).get(key) if isinstance(lock.get("images"), dict) else None
    if not isinstance(spec, dict) or not spec.get("repository"):
        raise CatalogError(output.EXIT_NOT_FOUND, f"the catalog has no image {key!r} for {entry.id}")
    project = _project_prefix(settings)
    repository = str(spec["repository"]).replace("{project}", project)
    prefix = repository.rsplit("/", 1)[0] if "/" in repository else project
    tag = spec.get("tag")
    try:
        if not tag and spec.get("tag_pattern"):
            tag = _newest_tag(ecr, repository, str(spec["tag_pattern"]))
            if not tag:
                raise CatalogError(output.EXIT_NOT_FOUND, f"no tag of {repository} matches {spec['tag_pattern']}")
        auth = containers.ecr_authorization(ecr, source, prefix)
        ref = containers.ImageRef(name=repository.rsplit("/", 1)[-1], repository=repository, tag=tag)
        digest = containers.resolve_digest(ecr, ref, source, prefix)
    except containers.ContainerError as err:
        raise CatalogError(err.code, err.message, err.hint) from None
    except CatalogError:
        raise
    except Exception as exc:  # noqa: BLE001 - botocore errors (DescribeImages) are only importable with boto3
        err = containers._aws_error(exc, f"looking up the images of {repository}", source, prefix)
        raise CatalogError(err.code, err.message, err.hint) from None
    return f"{auth.host}/{repository}@{digest}"


def _placeholder_value(name: str, settings: Any) -> str | None:
    """Deploy-time placeholders this machine can fill: only the Region (EDH's, which PAI shares)."""
    if name == "aws.region":
        return getattr(settings, "region", None) if settings is not None else None
    return None


def catalog_constants(entry: Entry, settings: Any) -> dict:
    """The entry's constants without a deployment: placeholders other than the Region cannot be filled here, so an
    optional constant group without values is left out, and anything else that needs a deployment is refused."""
    constants = entry.constants
    unresolved = {}
    resolved = {}
    for name, value in constants.items():
        missing = []

        def fill(match):
            found = _placeholder_value(match.group(1), settings)
            if found is None:
                missing.append(match.group(1))
                return match.group(0)
            return found

        text = PLACEHOLDER_RE.sub(fill, value)
        if missing:
            unresolved[name] = missing
        else:
            resolved[name] = text
    for group_name, group in entry.constant_groups.items():
        members = [m for m in group.get("members") or [] if m in constants]
        open_members = [m for m in members if m in unresolved]
        if not open_members:
            continue
        if len(open_members) == len(members) and not group.get("required"):
            for member in members:
                unresolved.pop(member, None)
                resolved.pop(member, None)
            continue
        raise CatalogError(output.EXIT_NOT_FOUND, f"{entry.id} is not deployed, and its {group_name} values come from "
                                                  "the deployment", hint=group.get("message") or
                           "Run it once it is deployed (pai edh catalog shows readiness), or on Batch.")
    if unresolved:
        names = ", ".join(sorted(unresolved))
        needs = sorted({p for missing in unresolved.values() for p in missing})
        hint = ("Set edh.region (pai edh init) or AWS_DEFAULT_REGION." if needs == ["aws.region"] else
                "These values come from the deployment: run it once the entry is deployed.")
        raise CatalogError(output.EXIT_NOT_FOUND, f"{entry.id} is not deployed here, and {names} cannot be filled on "
                                                  f"this machine ({', '.join(needs)})", hint=hint)
    return resolved


def deployed_constants(entry: Entry, definition: Mapping) -> dict:
    """The deployed definition's environment without the values this run sets itself (settings, inputs, run
    variables) and without the S3 output variables."""
    env = definition_env(definition)
    drop = set(RUN_VARIABLES)
    drop |= {spec.get("env") for spec in entry.settings.values() if isinstance(spec, dict)}
    for spec in entry.inputs.values():
        if isinstance(spec, dict):
            drop |= {spec.get("env"), spec.get("env_bucket"), spec.get("env_prefix")}
    drop |= set((entry.outputs.get("env") or {}).keys())
    return {name: value for name, value in env.items() if name not in drop}


def local_contract(contract: Mapping) -> str:
    """The deployed run contract for a local run: records in the run directory, no outputs bucket, so no S3 output
    variable is set."""
    local = copy.deepcopy(dict(contract))
    local["records"] = LOCAL_RECORDS_URI
    outputs = dict(local.get("outputs") or {})
    outputs["bucket"] = None
    outputs["env"] = {}
    local["outputs"] = outputs
    return json.dumps(local, separators=(",", ":"))


def _aws_files(home: Path) -> Path:
    return home / ".aws"


def aws_access(needs_aws: bool, options: LocalOptions, machine: Machine, runtime: containers.Runtime,
               settings: Any, warnings: list) -> tuple:
    """(how the container reaches AWS, the ``--volume`` items, the extra variables, the names passed by name)."""
    names = []
    for name in options.env_names or ():
        if not AWS_PASS_RE.match(str(name)):
            raise CatalogError(output.EXIT_USAGE, f"--pass-env {name}: only AWS_* variables are passed into a local "
                                                  "run by name; settings use their own flags")
        if name not in machine.environ:
            raise CatalogError(output.EXIT_USAGE, f"--pass-env {name}: {name} is not set in your environment")
        names.append(str(name))
    if options.aws_profile:
        if not re.match(r"^[A-Za-z0-9_.+@-]{1,64}$", options.aws_profile):
            raise CatalogError(output.EXIT_USAGE, f"invalid --aws-profile {options.aws_profile!r}")
        folder = _aws_files(machine.home_dir())
        if not folder.is_dir():
            raise CatalogError(output.EXIT_USAGE, f"--aws-profile needs {folder}; it does not exist")
        extra = {"AWS_PROFILE": options.aws_profile, "AWS_CONFIG_FILE": f"{CONTAINER_AWS_DIR}/config"}
        if (folder / "credentials").exists():
            extra["AWS_SHARED_CREDENTIALS_FILE"] = f"{CONTAINER_AWS_DIR}/credentials"
        warnings.append(f"--aws-profile mounts {folder} read-only: the container can read every profile in it")
        return f"profile {options.aws_profile}", [f"{folder}:{CONTAINER_AWS_DIR}:ro"], extra, names
    if names:
        return "environment", [], {}, names
    if not needs_aws:
        return None, [], {}, []
    try:
        session = machine.session(None, getattr(settings, "region", None) if settings is not None else None)
        source = containers.credential_source(session) if session is not None else None
    except containers.ContainerError:
        source = None
    except CatalogError:
        source = None
    if source == "machine-role":
        if runtime.name == "docker":
            warnings.append("Docker's bridged network may not reach the instance metadata service; pass "
                            "--aws-profile NAME if the run cannot read S3")
        return "machine-role", [], {}, []
    raise CatalogError(output.EXIT_USAGE, "this run reads from S3, and the container gets no AWS credentials by "
                                          "default", hint="Pass --aws-profile NAME (mounts ~/.aws read-only), or pass "
                                                          "AWS variables by name (--env AWS_ACCESS_KEY_ID ...); on an "
                                                          "EDH desktop with rootless Podman the desktop role is used "
                                                          "when it may read the data.")


# ----------------------------------------------------------------------------------------------- planning

def runs_base(options: LocalOptions, settings: Any, machine: Machine) -> Path:
    configured = options.out or _block(settings, "runs").get("local_dir") or DEFAULT_RUNS_DIR
    text = str(configured)
    if text.startswith("~"):
        text = str(machine.home_dir()) + text[1:]
    base = Path(text)
    if not base.is_absolute():
        base = Path.cwd() / base
    real = os.path.realpath(base)
    if containers.host_mount_problem(real, machine.environ):
        raise CatalogError(output.EXIT_USAGE, f"--out {configured}: the run directory would expose the host system "
                                              "or a container runtime to the container")
    return Path(real)


def require_local_backend(entry: Entry) -> dict:
    """The entry's local backend; exit 4 when the catalog declares none (or ``supported: false``)."""
    local = entry.backend("local")
    if local is None:
        note = entry.docs.get("maturity_note") or entry.compiled.get("maturity_note")
        raise CatalogError(output.EXIT_NOT_FOUND, f"{entry.id} has no local backend in the catalog",
                           hint=f"Run it through EDH instead: pai edh run {entry.id}" + (f" ({note})" if note else ""),
                           kind="not-found")
    return local


def plan_local(request: RunRequest, options: LocalOptions, machine: Machine, *, definition: Mapping | None = None,
               lock: Mapping | None = None, settings: Any = None, definitions: Iterable = (),
               pending_ok: bool = False) -> LocalPlan:
    """The exact local run of ``request``. Read-only: it may read ECR (the digest) but pulls and writes nothing.

    ``pending_ok`` accepts input folders that do not exist yet (a pipeline step that reads the outputs of an
    earlier local step, planned before that step ran); they are checked again when the step starts.
    """
    entry = request.entry
    local = require_local_backend(entry)
    warnings: list = []
    try:
        runtime = containers.find_runtime(options.runtime, machine.environ, machine.which)
    except containers.ContainerError as err:
        raise CatalogError(output.EXIT_USAGE, err.message, INSTALL_HINT, kind="needs-runtime") from None

    wanted = entry.gpus if options.gpus is None else int(options.gpus)
    if options.gpus is not None and options.gpus < (1 if entry.gpus else 0):
        raise CatalogError(output.EXIT_USAGE, "--gpus must be at least 1")
    devices: list = []
    if wanted > 0:
        count = containers.gpu_count(machine.environ, machine.which, machine.runner)
        cdi = containers.cdi_devices(machine.environ, machine.which, machine.runner, machine.cdi_dirs) if count else set()
        devices = choose_devices(entry, wanted, count, cdi, warnings)
        check_gpu_memory(entry, local, wanted, machine, warnings)
        if wanted != entry.gpus:
            check_rules(entry, request.settings, wanted)
            warnings.append(f"{entry.id} is sized for {entry.gpus} GPU(s); this run uses {wanted}")

    # Image and constants: the deployment's, else the catalog's tag in ECR.
    if definition is not None:
        image = definition_image(definition) or ""
        if "@sha256:" not in image:
            raise CatalogError(output.EXIT_NOT_FOUND, f"the deployed definition of {entry.id} names no image digest")
        contract = definition_contract(definition)
        contract_name = "v1" if contract else "none"
        image_source = "definition"
        constants = deployed_constants(entry, definition)
    else:
        session = machine.session(None, getattr(settings, "region", None) if settings is not None else None)
        if session is None:
            raise CatalogError(output.EXIT_AUTH, f"{entry.id}: no deployed definition was found and no AWS credentials "
                                                 "are available to find the image in ECR",
                               hint="Sign in to EDH (pai edh login) to use the deployed definition, or sign in to "
                                    "AWS.")
        try:
            source = containers.credential_source(session)
        except containers.ContainerError as err:
            raise CatalogError(err.code, err.message, err.hint) from None
        image = catalog_image(entry, lock or {}, settings, session.client("ecr"), source)
        contract, contract_name, image_source = None, "none", "catalog-tag"
        constants = catalog_constants(entry, settings)
        warnings.append(f"{entry.id} is not deployed (or EDH was not asked): the image and the constants come from the "
                        "catalog, not from a deployment, and the image has no run contract")
    parts = containers._split_reference(image)
    if parts is None or not parts[3]:
        raise CatalogError(output.EXIT_NOT_FOUND, f"cannot use the image reference {image!r}")
    host, repository, _, digest = parts
    prefix = repository.rsplit("/", 1)[0] if "/" in repository else containers.DEFAULT_PREFIX
    try:
        pull_ref = containers.parse_image_ref(image, prefix)
    except containers.ContainerError as err:
        raise CatalogError(err.code, err.message, err.hint) from None

    # Environment, passed by name.
    env: dict = {}
    env.update(constants)
    for name, value in request.settings_env():
        env[name] = value
    unset: set = set()
    for key in entry.inputs:
        binding = request.inputs.get(key)
        if binding is None:
            continue
        for name, value in input_env(entry, binding):
            env[name] = value
        if binding.local_dir is not None:
            unset |= set((entry.inputs[key].get("local") or {}).get("unset") or [])
    for name in unset:
        env.pop(name, None)
    env["PAI_RUN_ID"] = request.run_id
    env["PAI_RUN_META"] = meta_json(request.meta)
    env["PAI_EDH_TIMEOUT_SECONDS"] = str(request.max_runtime_s)
    env["PAI_BACKEND"] = "local"
    env["PAI_EDH_PROFILE"] = entry.id
    env.setdefault("PAI_CATALOG", entry.marker)
    if contract is not None:
        env["PAI_RUN_CONTRACT"] = local_contract(contract)

    # AWS needs: declared, a bound S3 input, or a resolved archive constant.
    reads = [name for name in entry.reads_constants if env.get(name)]
    needs_aws = bool(local.get("requires_aws")) or any(b.uri for b in request.inputs.values()) or bool(reads)
    aws, aws_mounts, aws_env, passed = aws_access(needs_aws, options, machine, runtime, settings, warnings)
    env.update(aws_env)
    for name, value in env.items():
        if not ENV_NAME_RE.match(name) or name in containers.NEVER_PASSED or name in containers.AWS_CREDENTIAL_VARS:
            raise CatalogError(output.EXIT_USAGE, f"refusing to pass {name} into the container")
        if "\0" in value or _secret_like(value):
            raise CatalogError(output.EXIT_USAGE, f"refusing to pass {name}: the value looks like a secret")

    # Mounts: the collect folders and the record folder in the run directory, the source tree, local inputs.
    run_dir = runs_base(options, settings, machine) / request.run_id
    if run_dir.exists():
        raise CatalogError(output.EXIT_CONFLICT, f"the run directory {run_dir} already exists")
    collect = [str(p) for p in local.get("collect") or []]
    mounts = [f"{run_dir}/outputs/{i}:{path}" for i, path in enumerate(collect)]
    if contract is not None:
        mounts.append(f"{run_dir}/record:{CONTAINER_RECORDS}")
    if options.mount_source:
        root = repo_root()
        dev_mounts = local.get("dev_mounts") or []
        if root is None:
            raise CatalogError(output.EXIT_USAGE, "--mount-source needs the PAI repository checkout")
        if not dev_mounts:
            warnings.append(f"{entry.id} declares no source folders to mount; --mount-source does nothing")
        for item in dev_mounts:
            src = (root / str(item.get("src"))).resolve()
            if root.resolve() not in (src, *src.parents):
                raise CatalogError(output.EXIT_USAGE, f"--mount-source: {item.get('src')} is outside the checkout")
            try:
                mounts.append(containers.parse_volume(f"{src}:{item.get('dst')}:ro"))
            except containers.ContainerError as err:
                raise CatalogError(err.code, err.message, err.hint) from None
    for key in entry.inputs:
        binding = request.inputs.get(key)
        if binding is not None and binding.local_dir is not None:
            mount = entry.inputs[key]["local"]["mount"]
            if pending_ok and not os.path.exists(binding.local_dir):
                mounts.append(f"{binding.local_dir}:{mount}:ro")
                continue
            try:
                mounts.append(containers.parse_volume(f"{binding.local_dir}:{mount}:ro"))
            except containers.ContainerError as err:
                raise CatalogError(err.code, err.message, err.hint) from None
    mounts += aws_mounts

    # Disk space for the run directory and, when the image must be pulled, for the image.
    scratch = entry.resources.get("scratch_gib")
    parent = run_dir.parent if run_dir.parent.exists() else machine.home_dir()
    free = machine.disk_free(str(parent)) if machine.disk_free else None
    if scratch and free is not None and free < int(scratch) * 2**30:
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} may write up to {scratch} GiB into {run_dir.parent}; "
                                              f"{free / 2**30:.0f} GiB are free", hint="Free space, or choose another "
                                                                                       "folder with --out DIR.")
    pull = not containers.image_present(runtime, image, machine.environ, machine.runner)
    if pull:
        storage = runtime_storage(runtime, machine)
        room = machine.disk_free(storage) if storage and machine.disk_free else None
        if room is not None and room < PULL_SPACE_WARN_GIB * 2**30:
            warnings.append(f"the image must be pulled into {storage}, which has {room / 2**30:.0f} GiB free; PAI's "
                            "images take 16 to 30 GB")

    # The runtime argv: values only by name.
    command = list(entry.command)
    entrypoint = None
    override = entry.entrypoint_override
    if override and contract is None:
        entrypoint, command = override[0], override[1:] + command  # contract v1 carries it in PAI_RUN_CONTRACT
    shm = entry.resources.get("shm_mib")
    argv = containers.run_argv(runtime, image, command, gpu=False, env_items=list(env) + passed, volumes=mounts,
                               shm_size=f"{int(shm)}m" if shm else None, name=request.run_id, entrypoint=entrypoint)
    extra = []
    for device in devices:
        extra += ["--device", device]
    for item in ulimit_items(entry, runtime, machine, warnings):
        extra += ["--ulimit", item]
    if options.limit_resources:
        if entry.resources.get("vcpus"):
            extra += ["--cpus", str(int(entry.resources["vcpus"]))]
        if entry.resources.get("memory_mib"):
            extra += ["--memory", f"{int(entry.resources['memory_mib'])}m"]
    argv = argv[:3] + extra + argv[3:]
    return LocalPlan(request=request, runtime=runtime, image=image, image_source=image_source, contract=contract_name,
                     devices=devices, argv=argv, env=env, passed_names=passed, run_dir=run_dir, mounts=mounts,
                     collect=collect, needs_aws=needs_aws, aws=aws, pull=pull, pull_ref=pull_ref, warnings=warnings,
                     gpus=wanted)


# ----------------------------------------------------------------------------------------------- execution

@dataclass
class LocalResult:
    state: str
    exit_code: int | None
    kind: str | None
    reason: str | None
    started_at: str | None
    ended_at: str | None
    run_dir: str
    log: str
    result: str | None = None

    def view(self) -> dict:
        return {"state": self.state, "exit_code": self.exit_code, "kind": self.kind, "reason": self.reason,
                "started_at": self.started_at, "ended_at": self.ended_at, "run_dir": self.run_dir, "log": self.log,
                "result": self.result}


def exit_kind(code: int | None) -> tuple:
    """(state, error kind, reason) of a container exit code."""
    if code == 0:
        return "succeeded", None, None
    if code == 124:
        return "timed-out", "timeout", "the run reached its max runtime (outputs were collected)"
    if code == 64:
        return "failed", "run-id-conflict", "the run id is already used by another run; nothing ran"
    if code == 137:
        return "failed", "oom", "the container was killed (out of memory, or SIGKILL)"
    if code in (125, 126, 127):
        return "failed", "exit-code", f"the container did not start (the runtime exited {code})"
    if code == 143:
        return "cancelled", "cancelled", "the container was terminated"
    return "failed", "exit-code", f"exit {code}"


def _pull(plan: LocalPlan, machine: Machine, out: Out, settings: Any) -> None:
    session = machine.session(None, getattr(settings, "region", None) if settings is not None else None)
    if session is None:
        raise CatalogError(output.EXIT_AUTH, PULL_DENIED_MESSAGE)
    prefix = plan.pull_ref.repository.rsplit("/", 1)[0]
    try:
        source = containers.credential_source(session, prefix)
        containers.pull_image(plan.pull_ref, runtime=plan.runtime, ecr=session.client("ecr"),
                              environ=machine.environ, runner=machine.runner, quiet=out.as_json, source=source,
                              prefix=prefix)
    except containers.ContainerError as err:
        if err.code == output.EXIT_AUTH:
            raise CatalogError(output.EXIT_AUTH, PULL_DENIED_MESSAGE, err.message) from None
        raise CatalogError(err.code, err.message, err.hint) from None


def _pai_run_status(run_dir: Path, entry_id: str, run_id: str) -> dict | None:
    """The status that pai-run (run-contract images) wrote into the run directory, if any."""
    path = run_dir / "record" / "v1" / "runs" / entry_id / run_id / "status.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def execute_local(plan: LocalPlan, machine: Machine, out: Out, *, settings: Any = None, record: dict | None = None,
                  on_started: Callable | None = None) -> LocalResult:
    """Pull if needed, start the container in the foreground and wait; the output goes to stderr and, redacted, to
    ``<run dir>/logs/container.log``. Ctrl-C stops the container (it is this machine's process)."""
    request = plan.request
    if plan.pull:
        _pull(plan, machine, out, settings)
    run_dir = plan.run_dir
    ensure_private_dir(run_dir)
    for sub in ["logs"] + [f"outputs/{i}" for i in range(len(plan.collect))] + (
            ["record"] if plan.contract == "v1" else []):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "logs" / "container.log"
    started = utcnow()
    if record is not None:
        write_private_json(local_record_path(request.run_id), record)
    env = containers.runtime_env(machine.environ, keep=plan.passed_names)
    env.update(plan.env)
    if on_started is not None:
        on_started()
    try:
        proc = machine.popen(plan.argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             bufsize=1, errors="replace")
    except OSError as exc:
        raise CatalogError(output.EXIT_USAGE, f"cannot run {plan.runtime.path}: {exc.strerror or exc}") from None
    interrupted = False
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        def pump():
            for line in proc.stdout:
                clean = redact(line.rstrip("\n"))
                log.write(clean + "\n")
                log.flush()
                click.echo(clean, err=True)  # stderr in both modes: stdout keeps the run id or the JSON document

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            interrupted = True
            code = _stop(proc)
        reader.join(timeout=5)
    ended = utcnow()
    if interrupted:
        state, kind, reason = "cancelled", "cancelled", "interrupted (Ctrl-C)"
    else:
        state, kind, reason = exit_kind(code)
    result = None
    wrapper = _pai_run_status(run_dir, request.entry.id, request.run_id) if plan.contract == "v1" else None
    if wrapper:
        result = wrapper.get("result")
        state = wrapper.get("state") or state
        kind = wrapper.get("kind") or kind
    status = {"schema": RUN_STATUS_SCHEMA, "run_id": request.run_id, "state": state, "exit_code": code,
              "reason": reason, "kind": kind, "attempt": 1,
              "timings": {"started_at": iso(started), "ended_at": iso(ended),
                          "runtime_s": int((ended - started).total_seconds())},
              "outputs": {"uri": f"file://{run_dir}/outputs/", "total_bytes": None, "partial": False, "manifest": []},
              "result": result, "logs": {"parts": 1, "truncated": False},
              "wrapper": {"version": None, "s3_client": "none", "degraded": plan.contract != "v1"},
              "updated_at": iso(ended)}
    write_private_json(run_dir / "status.json", status)
    return LocalResult(state=state, exit_code=code, kind=kind, reason=reason, started_at=iso(started),
                       ended_at=iso(ended), run_dir=str(run_dir), log=str(log_path), result=result)


def _stop(proc) -> int:
    """Ctrl-C: the runtime got the interrupt too (same terminal); wait for it, then terminate and kill."""
    for action, wait in ((None, 20), ("terminate", 10), ("kill", 5)):
        if action == "terminate":
            proc.send_signal(signal.SIGTERM)
        elif action == "kill":
            proc.kill()
        try:
            return proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        except KeyboardInterrupt:
            continue
    return proc.returncode if proc.returncode is not None else EXIT_INTERRUPTED


# ----------------------------------------------------------------------------------------------- summary

def describe_plan(plan: LocalPlan, out: Out) -> None:
    request, entry = plan.request, plan.request.entry
    image = containers._split_reference(plan.image)
    short = f"{image[1]}@{image[3][:19]}" if image else plan.image
    settings = " ".join(f"{name}={value}" for name, value in request.settings_env())
    out.info(f"entry     {entry.id} v{entry.version}" + (f" ({entry.maturity})" if entry.maturity else "")
             + f" · preset {request.preset}")
    out.info(f"backend   local · {plan.runtime.name} · {plan.gpus} GPU(s)"
             + (f" ({', '.join(plan.devices)})" if plan.devices else ""))
    out.info(f"image     {short} (run contract {plan.contract}; "
             + ("from the deployed definition" if plan.image_source == "definition" else "the catalog's tag in ECR")
             + ("; pulled first" if plan.pull else "") + ")")
    if settings:
        out.info(f"settings  {settings}")
    for key, binding in request.inputs.items():
        out.info(f"input     {entry.input_flag(key)} {binding.local_dir or binding.uri}")
    out.info(f"runtime   max {human_duration(request.max_runtime_s)}"
             + (" (the run contract stops it)" if plan.contract == "v1" else " (not enforced: image without the run "
                                                                              "contract)"))
    out.info(f"outputs   {plan.run_dir}/outputs/" + (f" ({', '.join(plan.collect)})" if plan.collect else ""))
    out.info(f"aws       {plan.aws or 'none (the container gets no AWS credentials)'}")
    out.info("cost      no extra cloud cost (uses this machine; an EDH desktop on workday hold keeps running while "
             "it is busy)")


# ----------------------------------------------------------------------------------------------- CLI glue

def local_options(func: Callable) -> Callable:
    """The ``--local`` options for ``pai edh run`` (and ``pai edh runs rerun``)."""
    options = [
        click.option("--gpus", type=click.IntRange(1, 8), default=None,
                     help="With --local: GPUs to use (default: the entry's)."),
        click.option("--mount-source", is_flag=True,
                     help="With --local: bind-mount the checkout's entrypoint and code over the image's (read-only)."),
        click.option("--aws-profile", default=None, metavar="NAME",
                     help="With --local: mount ~/.aws read-only and use this profile inside the container."),
        click.option("--out", "out_dir", default=None, metavar="DIR",
                     help="With --local: folder of the run directories (default: edh.runs.localDir or ~/pai-runs)."),
        click.option("--runtime", "runtime_choice", type=click.Choice(containers.RUNTIMES), default=None,
                     help="With --local: container runtime (default: podman, else docker)."),
        click.option("--limit-resources", is_flag=True,
                     help="With --local: limit the container to the entry's vCPUs and memory."),
        click.option("--pass-env", "pass_env", multiple=True, metavar="AWS_NAME",
                     help="With --local: pass this AWS_* variable from your environment into the container by name "
                          "(repeatable; the value never appears on a command line)."),
    ]
    for option in reversed(options):
        func = option(func)
    return func


def options_from(gpus=None, mount_source=False, aws_profile=None, out_dir=None, runtime_choice=None,
                 limit_resources=False, env_names=()) -> LocalOptions:
    return LocalOptions(gpus=gpus, mount_source=bool(mount_source), aws_profile=aws_profile, out=out_dir,
                        runtime=runtime_choice, limit_resources=bool(limit_resources), env_names=tuple(env_names or ()))


def settings_and_client(ctx: click.Context):
    """EDH settings and client when they can be made; (settings or None, None) otherwise. A local run works
    without EDH; it only loses the deployed definition."""
    from pai.edh import cmd_batch

    obj = ctx.find_object(dict) or {}
    try:
        return cmd_batch._session(ctx)
    except Exception as exc:  # noqa: BLE001 - invalid or missing settings: the local run continues without EDH
        if as_catalog_error(exc) is None:
            raise
        return obj.get("settings"), None


def find_deployed(client, entry: Entry, settings: Any, out: Out) -> tuple:
    """(definition, all visible definitions) from EDH's listing, or (None, []) when EDH cannot be asked."""
    if client is None:
        out.warn("not signed in to EDH: the image and the constants come from the catalog, not from the deployment "
                 "(pai edh login)")
        return None, []
    try:
        definitions = visible_definitions(client)
    except Exception as exc:  # noqa: BLE001 - EDH errors only mean "no deployment known"
        err = as_catalog_error(exc)
        if err is None:
            raise
        if err.code == output.EXIT_AUTH:
            out.warn("not signed in to EDH (or the token cannot list job definitions): the image and the constants "
                     "come from the catalog, not from the deployment (pai edh login)")
        else:
            out.warn(f"cannot read the deployed definitions from EDH ({err.message}); using the catalog's image")
        return None, []
    from pai.edh import cmd_batch

    return pick_definition(definitions, entry.id, cmd_batch._batch_setting(settings, "name_prefix")), definitions


def _local_status(record: Mapping) -> str | None:
    folder = (record.get("outputs") or {}).get("local_dir")
    if not folder:
        return None
    try:
        return json.loads((Path(str(folder)) / "status.json").read_text(encoding="utf-8")).get("state")
    except (OSError, ValueError, AttributeError):
        return None


def resolve_local_input(lock: Mapping, entry: Entry, key: str, value: str, out: Out) -> InputBinding:
    """An input value of a local run: an S3 URI, a local directory, or the run id of an earlier run on this
    machine (a local run feeds its first collected folder; a cloud run its outputs prefix)."""
    spec = entry.inputs.get(key)
    if not isinstance(spec, dict):
        raise CatalogError(output.EXIT_USAGE, f"{entry.id} has no input {key!r}")
    flag = entry.input_flag(key)
    text = str(value).strip()
    if text.startswith("s3://"):
        return bind_uri(entry, key, text)
    if os.path.isdir(os.path.expanduser(text)):
        return bind_local_dir(entry, key, text)
    if not (RUN_ID_RE.match(text) and local_run_exists(text)):
        raise CatalogError(output.EXIT_USAGE, f"{flag} {text!r}: expected an S3 URI, a local directory or the run id "
                                              "of an earlier run on this machine")
    record = read_private_json(local_record_path(text))
    producer_id = (record.get("entry") or {}).get("id")
    kinds = [str(k) for k in spec.get("kinds") or []]
    producer = find_entry(lock, producer_id) if producer_id in (lock.get("entries") or {}) else None
    produced = set(producer.produced_kinds) if producer is not None else set()
    if kinds and not produced & set(kinds):
        raise CatalogError(output.EXIT_USAGE, f"{flag} expects {' or '.join(kinds)}; run {text} of {producer_id} "
                                              "produces none of them")
    kind = next((k for k in kinds if k in produced), None)
    if producer is not None and kind:
        check_requirements(entry, key, producer_attributes(producer, kind, record.get("settings") or {}),
                           f"run {text}", out)
    if (record.get("backend") or {}).get("kind") == "local":
        state = _local_status(record)
        if state != "succeeded":
            raise CatalogError(output.EXIT_USAGE, f"{flag} {text}: that local run did not succeed "
                                                  f"({state or 'no status'}); only succeeded runs can be bound")
        binding = bind_local_dir(entry, key, str(Path(str(record["outputs"]["local_dir"])) / "outputs" / "0"))
        binding.from_run, binding.from_entry, binding.kind = text, producer_id, kind
        return binding
    uri = (record.get("outputs") or {}).get("uri")
    if not uri:
        raise CatalogError(output.EXIT_USAGE, f"{flag} {text}: the record names no outputs; pass the S3 URI")
    return bind_uri(entry, key, str(uri), from_run=text, from_entry=producer_id, kind=kind)


def run_entry_locally(ctx: click.Context, entry_id: str, *, preset: str | None = None,
                      flag_values: Mapping | None = None, set_pairs: Sequence = (), inputs: Mapping | None = None,
                      max_runtime: Any = None, allow_long: bool = False, name: str | None = None,
                      label: str | None = None, options: LocalOptions | None = None, dry_run: bool = False,
                      yes: bool = False, as_json: bool = False, after: Sequence = (),
                      command: str = "run") -> None:
    """``pai edh run ENTRY --local``: resolve, check, confirm, then run in the foreground (exits via ``ctx``).

    ``flag_values`` are the typed setting flags (key: value), ``set_pairs`` the ``--set KEY=VALUE`` items,
    ``inputs`` the input flags (key: S3 URI, local directory or the run id of an earlier run on this machine).
    """
    obj = ctx.find_object(dict) or {}
    options = options or LocalOptions()

    def body(out: Out):
        if after:
            raise CatalogError(output.EXIT_USAGE, "--after needs AWS Batch: a local run cannot wait for another run "
                                                  "(use pai edh pipeline)")
        settings, client = settings_and_client(ctx)
        lock = catalog_lock(obj, settings)
        entry = find_entry(lock, entry_id)
        require_local_backend(entry)
        machine = Machine.from_obj(obj)
        set_settings, set_inputs = split_set_pairs(entry, set_pairs)
        inputs_given = dict(set_inputs)
        inputs_given.update({k: v for k, v in (inputs or {}).items() if v not in (None, "")})  # input flags win
        preset_name, values = resolve_settings(entry, preset, set_settings, flag_values or {})
        check_rules(entry, values, options.gpus if options.gpus is not None else entry.gpus)
        seconds = resolve_max_runtime(entry, preset_name, max_runtime, allow_long)
        bindings = {}
        for key, value in inputs_given.items():
            if value not in (None, ""):
                bindings[key] = resolve_local_input(lock, entry, key, value, out)
        definition, definitions = find_deployed(client, entry, settings, out)
        missing = []
        for key, spec in entry.inputs.items():
            if not isinstance(spec, dict) or key in bindings or not spec.get("required"):
                continue
            default = _deployed_input_default(entry, key, definition)
            if default:
                bindings[key] = bind_uri(entry, key, default)
            else:
                missing.append(entry.input_flag(key))
        if missing:
            raise CatalogError(output.EXIT_USAGE, f"{entry.id} needs {', '.join(missing)}")
        now = utcnow(obj)
        run_id = check_run_id(name) if name else new_run_id(entry.id, now)
        if name and local_run_exists(name):
            raise CatalogError(output.EXIT_CONFLICT, f"run id {name} is already used on this machine")
        from pai.edh import cmd_batch

        user = cmd_batch._user(settings, client) if settings is not None else None
        meta = run_meta(preset=preset_name, parents=[b.from_run for b in bindings.values() if b.from_run],
                        label=check_label(label), user=user, submitted=iso(now),
                        git=git_state(repo_root(), machine.runner, machine.which))
        request = RunRequest(entry=entry, run_id=run_id, preset=preset_name, settings=values, inputs=bindings,
                             max_runtime_s=seconds, meta=meta, label=meta["label"])
        plan = plan_local(request, options, machine, definition=definition, lock=lock, settings=settings,
                          definitions=definitions)
        for warning in plan.warnings:
            out.warn(warning)
        if dry_run:
            data = dict(plan.view(), dry_run=True)

            def human(d):
                out.line(shlex.join(d["argv"]))
                out.info("environment (passed by name):")
                for key_name in sorted(d["env"]):
                    out.info(f"  {key_name}={d['env'][key_name]}")
            return data, human
        out.line(run_id)
        describe_plan(plan, out)
        confirm(out, obj, yes, f"Start {entry.id} on this machine?")
        record = run_record(request, backend={"kind": "local", "runtime": plan.runtime.name},
                            image={"uri": plan.image, "base_uri": None, "contract": plan.contract},
                            request_form={"argv": plan.argv, "env_names": sorted(plan.env)}, tool="local",
                            user=user, cluster_id=getattr(settings, "cluster_id", None),
                            outputs={"records_uri": f"file://{plan.run_dir}/record",
                                     "local_dir": str(plan.run_dir)})
        result = execute_local(plan, machine, out, settings=settings, record=record)
        data = dict(plan.view(), **result.view())
        code = output.EXIT_OK
        if result.state == "cancelled" and result.reason and "Ctrl-C" in result.reason:
            code = EXIT_INTERRUPTED
        elif result.state != "succeeded":
            code = EXIT_RUN_FAILED

        def human(d):
            out.info(f"{d['state'].upper():<10} exit {d['exit_code']}" + (f" · {d['reason']}" if d.get("reason") else ""))
            if d.get("result"):
                out.info(f"result    {d['result']}")
            out.info(f"outputs   {d['run_dir']}/outputs/")
            out.info(f"log       {d['log']}")
        if code != output.EXIT_OK:
            raise CatalogError(code, f"{entry.id} run {run_id} {result.state}" + (f": {result.reason}" if result.reason
                                                                                  else ""),
                               hint=f"Log: {result.log}", kind=result.kind, data=data)
        return data, human

    run_body(ctx, command, as_json, body)


def _deployed_input_default(entry: Entry, key: str, definition: Mapping | None) -> str | None:
    """An input's default: the deployed definition's resolved value, else a default without placeholders."""
    spec = entry.inputs.get(key) or {}
    if definition is not None and spec.get("env"):
        value = definition_env(definition).get(spec["env"])
        if value and S3_RE.match(value):
            return value
    default = spec.get("default")
    if default and not PLACEHOLDER_RE.search(str(default)) and S3_RE.match(str(default)):
        return str(default)
    return None
