"""``pai edh catalog`` and ``pai edh run``: run PAI training-job catalog entries through EDH.

The catalog is the lock file that ``pai edh catalog compile`` writes from the YAML sources under
``edh-on-aws/catalog/`` (``edh.catalog.lock`` names another lock, for example a team overlay's). The CLI reads only
the lock, with the standard library: every entry becomes a command of ``pai edh run`` with typed setting flags,
input flags, presets and run options, generated when the command is looked up (``pai --help`` stays fast).

How ``pai edh run ENTRY`` resolves a request (steps 1 to 6 make no network call):

1. Values: the entry's defaults, then the preset (``--preset``, default the entry's own), then ``--set KEY=VALUE``,
   then the setting flags. Every value is checked against its type and range, the entry's rules and the secret
   refusal: environment values are visible in EDH's logs and in the job description, so secrets never travel there.
2. The max runtime: the preset's, or ``--max-runtime`` (above the preset's only with ``--allow-long``, never above
   the entry's limit). A timeout is always sent.
3. The run id ``<entry>-<yymmdd>-<hhmmss>-<4 hex>`` (UTC), assigned before anything is sent; it is also the job name
   and the outputs folder ``edh-runs/<entry>/<run id>/``.
4. Readiness: at most three EDH reads with the engineer's own token (Batch job definitions and queues; the EKS
   clusters through ``pai.edh.eks_backend``), cached for 60 s in the owner-only state directory. ``--backend auto``
   takes the first ready backend of the entry's preference order.
5. The exact EDH form, priced (AWS Price List with the caller's own credentials, else EDH's pricing endpoint with
   the token), shown and confirmed. ``--dry-run`` stops here and sends nothing; ``--plan-out`` saves it.
6. A local record (``<state dir>/runs/<run id>.json``, owner-only), then one POST that is never retried; a lost
   reply is looked up by the run id in the owner's own listing before anyone submits again.
7. With ``--watch`` the run is followed to its end (EDH's listing at most once a minute) and the exit code is the
   outcome. Ctrl-C stops watching only; the run continues.

Batch: ``POST /api/containers/batch/job`` with the definition's ACTIVE revision ARN, its ``pai:queue``, an
``execution_timeout`` and ``envVars`` (run id, run metadata, the max runtime, every setting in catalog order, the
inputs; in legacy mode, for an image without the run contract, also the rendered output variables). Never sent:
scheduling priority, job attempts, vCPU and memory, consumable resources, array size or any owner field: EDH takes
the owner from the token and tags the job with it.

EKS: the CLI computes the entry's values and calls ``pai.edh.eks_backend`` (``EKS_INTERFACE``), which owns EDH's EKS
form, submit, listing and cancel. Without that module the EKS backend reads "not deployed".

No boto3 client for AWS Batch or Kubernetes is ever created here; AWS is used only for reads with the caller's own
credentials (prices, run records, logs).

Exit codes (``pai.edh/v1``): 0 ok, 1 aborted, 2 usage, 3 auth, 4 not found or not ready, 5 EDH error, 6 watch
timeout, 7 transport, 8 conflict, 10 run failed (``error.kind`` says how), 130 interrupted (the run continues).
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping

import click

from pai import __version__
from pai.edh import cmd_batch as batch
from pai.edh import output, pricing
from pai.edh.client import EdhAuthError, EdhError, EdhFeatureUnavailable, EdhNotLoggedIn
from pai.edh.config import EdhConfigError
from pai.edh.credentials import redact, state_dir

BatchFailure = batch.BatchFailure
EXIT_OK = batch.EXIT_OK
EXIT_ABORTED = batch.EXIT_ABORTED
EXIT_USAGE = batch.EXIT_USAGE
EXIT_AUTH = batch.EXIT_AUTH
EXIT_NOT_FOUND = batch.EXIT_NOT_FOUND
EXIT_EDH = batch.EXIT_EDH
EXIT_TIMEOUT = batch.EXIT_TIMEOUT
EXIT_TRANSPORT = batch.EXIT_TRANSPORT
EXIT_CONFLICT = batch.EXIT_CONFLICT
EXIT_RUN_FAILED = batch.EXIT_RUN_FAILED
EXIT_INTERRUPTED = batch.EXIT_INTERRUPTED

LOCK_SCHEMA = "pai.edh/job-catalog-lock-v1"
RUN_SCHEMA = "pai.edh.run/v1"
PLAN_SCHEMA = "pai.edh/run-plan-v1"
DEFAULT_LOCK = "edh-on-aws/catalog/catalog.lock.json"
MAX_LOCK_BYTES = 8 * 1024 * 1024
BACKENDS = ("batch", "eks")
READY = ("ready", "ready (drift)", "ready (legacy)")
NOT_DECLARED = "—"
OUTPUTS_ROOT = batch.CATALOG_OUTPUTS_ROOT          # edh-runs/
DEFAULT_OUTPUTS_EXPIRE_DAYS = 14                    # the Foundation's lifecycle rule on the checkpoints bucket
CACHE_SECONDS = 60
ENV_BUDGET_BYTES = 4096                             # the largest envVars JSON the CLI sends
META_BUDGET_BYTES = 1024
MAX_DEPENDENCIES = batch.MAX_DEPENDENCIES
MAX_RUNTIME_SECONDS = 86400
MIN_RUNTIME_SECONDS = batch.MIN_TIMEOUT_SECONDS

RUN_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$")
ENTRY_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
LABEL_VALUE_RE = re.compile(r"^(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)$")  # Kubernetes label values
S3_URI_RE = re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/(\S*)$")
_PLACEHOLDER = re.compile(r"^\{[a-z][a-z0-9_.]*\}$")
_RUNTIME_TEMPLATE = re.compile(r"\{(run\.id|outputs\.prefix|outputs\.uri|outputs\.bucket)\}")
_NUMBER = re.compile(r"^-?[0-9]+(\.[0-9]+)?([eE]-?[0-9]+)?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
RESERVED_PREFIXES = ("PAI_", "AWS_", "NVIDIA_")
CONSTANT_ONLY = frozenset({"HF_ENDPOINT", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "PYTHONUNBUFFERED"})
# Form fields a catalog run never sends (on top of the low-level command's NEVER_SENT).
CATALOG_NEVER_SENT = batch.NEVER_SENT | {"consumableResources", "array_size", "instance_type"}

# Watch cadence: EDH's listing fans out over every queue and status, so it is read at most once a minute and shared
# by every watched run; run records (heartbeat, status) every 30 s when they are readable.
LIST_SECONDS = 60
RECORDS_SECONDS = 30
TICK_SECONDS = 5
LOST_LISTINGS = 3
LOST_SECONDS = 180
HINT_SECONDS = 600

# The interface this module calls in pai/edh/eks_backend.py (owned by the EKS front door):
#   entry_readiness(client, settings, entries, *, cluster=None) -> {entry_id: {"state", "reason", "fix", "cluster",
#       "clusters", "namespace", "image", "instance_type", "contract", "outputs_bucket", "records"}}
#       entries: {entry_id: {"digest": "sha256:<64 hex>", "marker": "v1/<version>/<12 hex>", "gpus": int,
#                            "pool": str | None}}; one GET of /api/containers/eks/list_clusters at most.
#   build_job_form(*, cluster, namespace, image, job_name, gpus, cpu, memory_gib, args, env, command=None) -> dict
#   submit_job(client, settings, form) -> {"name", "cluster", "namespace", "uid", "verified", "warnings"}
#   list_jobs(client, settings, *, namespace=None) -> [{"name", "uid", "cluster", "namespace", "state", "reason",
#       "created_at", "started_at", "completed_at", "owner"}]; an empty list means "unknown"
#   cancel_job(client, settings, *, cluster, namespace, name) -> None
EKS_INTERFACE = ("entry_readiness", "build_job_form", "submit_job", "list_jobs", "cancel_job")

_json_option = click.option("--json", "as_json", is_flag=True, help="Print pai.edh/v1 JSON (JSON Lines with --watch).")


# =============================================================================================================
# Patch points (tests replace these; nothing else here reads the clock, sleeps or starts git)
# =============================================================================================================

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _monotonic() -> float:
    return time.monotonic()


def _random_hex() -> str:
    return secrets.token_hex(2)


def aws_session(settings, region: str | None):
    """A boto3 session with the caller's own AWS credentials, or None (reads only: records, logs, artifacts)."""
    return batch.aws_session(settings, region)


def price_quote(instance_type: str, region: str | None, settings, client, reasons: list | None = None):
    """The hourly On-Demand price: the AWS Price List API with the caller's credentials, else EDH's pricing
    endpoint with the token (``pai.edh.pricing.quote``); None when neither answers."""
    return pricing.quote(instance_type, region, settings, client=client, reasons=reasons)


def checkout_state() -> tuple:
    """``(first 12 hex of HEAD, dirty)`` of the PAI checkout, or ``(None, None)``; git runs without a shell."""
    root = checkout_root()
    if root is None:
        return None, None
    try:
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=5, check=False)
        if head.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head.stdout.strip()):
            return None, None
        status = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True, timeout=10, check=False)
        return head.stdout.strip()[:12], bool(status.stdout.strip()) if status.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None, None


# =============================================================================================================
# Small helpers
# =============================================================================================================

def _obj(ctx: click.Context) -> dict:
    obj = ctx.find_object(dict)
    return obj if isinstance(obj, dict) else {}


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(key)).lower()


def team_block(settings, name: str) -> dict:
    """A team sub-block of the edh settings (``edh.catalog``, ``edh.runs``, ``edh.eks``), keys in snake_case."""
    block = getattr(settings, name, None)
    if isinstance(block, str):
        try:
            block = json.loads(block) if block.strip() else None
        except ValueError:
            block = None
    if not isinstance(block, Mapping):
        return {}
    return {_snake(k): v for k, v in block.items() if not str(k).startswith("_")}


def checkout_root() -> Path | None:
    try:
        from pai import config as pai_config  # walks up to the repository's config.json
    except FileNotFoundError:
        return None
    return Path(pai_config.REPO_ROOT)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(dt, datetime) else None


def parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)  # AWS Batch epoch milliseconds
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def duration_s(text: Any, flag: str = "duration", default_unit: str = "s") -> int:
    """Seconds of ``90s``, ``30m``, ``2h`` (or a bare number in ``default_unit``)."""
    if isinstance(text, bool):
        raise BatchFailure(EXIT_USAGE, f"{flag}: {text!r} is not a duration")
    if isinstance(text, int):
        return text
    return batch._seconds(str(text), default_unit, flag)


def human_duration(seconds) -> str:
    return batch._human_duration(seconds)


def money(amount: float | None) -> str:
    return "—" if amount is None else f"${amount:,.2f}"


def short_image(uri: Any) -> str:
    return batch._short_image(uri)


def split_s3(uri: Any) -> tuple | None:
    match = S3_URI_RE.match(str(uri or ""))
    return (match.group(1), match.group(2)) if match else None


def looks_secret(text: str) -> bool:
    return bool(batch._SECRET_VALUE.search(text)) or redact(text) != text


def _write_private(path: Path, data: Any) -> None:
    """Write JSON owner-only (file 0600, folder 0700), atomically (temporary file, then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=False, default=str)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _owner_only_dir(path: Path) -> bool:
    if os.name == "nt":
        return True
    try:
        st = path.stat()
    except OSError:
        return False
    return st.st_uid == os.getuid() and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _read_private(path: Path) -> Any:
    """JSON from an owner-only folder of the state directory, else None (unreadable, foreign, not JSON)."""
    if not _owner_only_dir(path.parent) or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# =============================================================================================================
# The catalog lock
# =============================================================================================================

class Entry:
    """One compiled catalog entry of the lock (``entries.<id>``: ``version``, ``digest``, ``docs``, ``compiled``)."""

    def __init__(self, entry_id: str, item: Mapping):
        self.id = entry_id
        self.item = dict(item)
        self.compiled = dict(item.get("compiled") or {})
        self.docs = dict(item.get("docs") or {})
        try:
            self.version = int(item.get("version") or self.compiled.get("version") or 0)
        except (TypeError, ValueError):
            self.version = 0
        self.digest = str(item.get("digest") or "")
        self.origin = str(item.get("origin") or "builtin")

    def _doc(self, key: str, default: Any = None) -> Any:
        value = self.docs.get(key)
        if value in (None, ""):
            value = self.compiled.get(key)
        return default if value in (None, "") else value

    def _map(self, key: str) -> dict:
        value = self.compiled.get(key)
        return dict(value) if isinstance(value, Mapping) else {}

    @property
    def title(self) -> str:
        return str(self._doc("title", self.id))

    @property
    def summary(self) -> str:
        return str(self._doc("summary", ""))

    @property
    def description(self) -> str:
        return str(self._doc("description", ""))

    @property
    def maturity(self) -> str:
        return str(self._doc("maturity", "preview"))

    @property
    def maturity_note(self) -> str:
        return str(self._doc("maturity_note", ""))

    @property
    def docs_path(self) -> str:
        return str(self._doc("docs", ""))

    @property
    def category(self) -> str:
        return str(self._doc("category", ""))

    @property
    def family(self) -> str:
        return str(self._doc("family", ""))

    @property
    def enabled_by_default(self) -> bool:
        return bool(self.compiled.get("enabled_by_default", True))

    @property
    def digest12(self) -> str:
        return self.digest.split(":", 1)[-1][:12]

    @property
    def marker(self) -> str:
        """The ``PAI_CATALOG`` value a definition deployed from this lock carries."""
        return str(self.item.get("marker") or f"v1/{self.version}/{self.digest12}")

    def _ordered(self, key: str) -> dict:
        """A map of the compiled entry in catalog order (the compiler's ``order`` lists; the lock's own keys are
        sorted, being canonical JSON)."""
        items = {k: dict(v) for k, v in self._map(key).items() if isinstance(v, Mapping)}
        order = (self.compiled.get("order") or {}).get(key) if isinstance(self.compiled.get("order"), Mapping) else None
        if isinstance(order, list):
            ordered = {k: items[k] for k in order if k in items}
            ordered.update({k: v for k, v in items.items() if k not in ordered})
            return ordered
        return items

    def _derived(self, *path: str) -> Any:
        value: Any = self.compiled.get("derived")
        for part in path:
            value = value.get(part) if isinstance(value, Mapping) else None
        return value

    image = property(lambda self: self._map("image"))
    entrypoint = property(lambda self: self._map("entrypoint"))
    resources = property(lambda self: self._map("resources"))
    backends = property(lambda self: self._map("backends"))
    settings = property(lambda self: self._ordered("settings"))
    inputs = property(lambda self: self._ordered("inputs"))
    presets = property(lambda self: self._ordered("presets"))
    limits = property(lambda self: self._map("limits"))
    outputs = property(lambda self: self._map("outputs"))
    policy = property(lambda self: self._map("policy"))
    constants = property(lambda self: self._map("constants"))

    @property
    def rules(self) -> list:
        return [r for r in self.compiled.get("rules") or [] if isinstance(r, Mapping)]

    @property
    def produces(self) -> list:
        return [p for p in self.compiled.get("produces") or [] if isinstance(p, Mapping)]

    @property
    def next_hooks(self) -> list:
        return [n for n in self.compiled.get("next") or [] if isinstance(n, Mapping)]

    @property
    def produced_kinds(self) -> list:
        return [str(p.get("kind")) for p in self.produces if p.get("kind")]

    def declares(self, backend: str) -> bool:
        return isinstance(self.backends.get(backend), Mapping)

    @property
    def preferred(self) -> list:
        order = [b for b in self.backends.get("preferred") or [] if b in BACKENDS and self.declares(b)]
        return order + [b for b in BACKENDS if self.declares(b) and b not in order]

    @property
    def contract(self) -> str:
        return str(self.image.get("contract") or "v1")

    @property
    def requires_contract(self) -> bool:
        return bool(self.image.get("requires_contract") or self.entrypoint.get("entrypoint"))

    @property
    def allows_command_override(self) -> bool:
        return bool(self.policy.get("allow_command_override", False))

    @property
    def allows_unlisted_env(self) -> bool:
        return bool(self.policy.get("allow_unlisted_env", False))

    @property
    def default_preset(self) -> str:
        presets = self.presets
        name = self.compiled.get("default_preset")
        return str(name) if name in presets else (next(iter(presets), "default"))

    @property
    def portal_preset(self) -> str:
        name = self.compiled.get("portal_preset")
        return str(name) if name in self.presets else self.default_preset

    @property
    def gpus(self) -> int:
        try:
            return int(self.resources.get("gpus") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def startup_s(self) -> int:
        derived = self._derived("runtime", "startup_s")
        if isinstance(derived, int):
            return derived
        value = self.limits.get("startup_allowance")
        return duration_s(value) if value else 0

    @property
    def cap_s(self) -> int:
        derived = self._derived("runtime", "max_runtime_s")
        if isinstance(derived, int):
            return min(MAX_RUNTIME_SECONDS, derived)
        value = self.limits.get("max_runtime")
        return min(MAX_RUNTIME_SECONDS, duration_s(value)) if value else MAX_RUNTIME_SECONDS

    def preset_runtime_s(self, preset: str) -> int:
        derived = self._derived("presets", preset, "max_runtime_s")
        if isinstance(derived, int):
            return derived
        spec = self.presets.get(preset) or {}
        value = spec.get("max_runtime")
        return duration_s(value) if value else self.cap_s

    def preset_expected_s(self, preset: str) -> int | None:
        derived = self._derived("presets", preset, "expected_s")
        if isinstance(derived, int):
            return derived
        duration = ((self.presets.get(preset) or {}).get("expected") or {}).get("duration")
        return duration_s(duration) if duration else None

    def _help(self, section: str, key: str, spec: Mapping) -> str:
        texts = self.docs.get("help") or {}
        nested = texts.get(section) if isinstance(texts.get(section), Mapping) else {}
        help_text = spec.get("help") or nested.get(key) or (texts.get(key) if isinstance(texts.get(key), str)
                                                            else "") or ""
        return " ".join(str(help_text).split())

    def setting_help(self, key: str) -> str:
        return self._help("settings", key, self.settings.get(key) or {})

    def input_help(self, key: str) -> str:
        return self._help("inputs", key, self.inputs.get(key) or {})

    def ref(self) -> dict:
        return {"id": self.id, "version": self.version, "digest": self.digest12, "origin": self.origin}


class Catalog:
    """The parsed lock: entries by id, plus the catalog-wide scopes and artifact kinds."""

    def __init__(self, data: Mapping, source: str):
        self.data = dict(data)
        self.source = source
        self.digest = str(data.get("catalog_digest") or "")
        self.scopes = {k: dict(v) for k, v in (data.get("scopes") or {}).items() if isinstance(v, Mapping)}
        self.kinds = {k: dict(v) for k, v in (data.get("kinds") or {}).items() if isinstance(v, Mapping)}
        self.pipelines = {k: v for k, v in (data.get("pipelines") or {}).items() if isinstance(v, Mapping)}
        self.entries: dict[str, Entry] = {}
        self.skipped: list[str] = []
        for entry_id, item in (data.get("entries") or {}).items():
            compiled = item.get("compiled") if isinstance(item, Mapping) else None
            if (not ENTRY_ID_RE.match(str(entry_id)) or not isinstance(compiled, Mapping)
                    or compiled.get("id", entry_id) != entry_id):
                self.skipped.append(str(entry_id))
                continue
            self.entries[str(entry_id)] = Entry(str(entry_id), item)

    def entry(self, entry_id: str) -> Entry:
        found = self.entries.get(entry_id)
        if found is not None:
            return found
        raise BatchFailure(EXIT_USAGE, unknown_entry_message(entry_id, self))

    def producers_of(self, kinds) -> list:
        wanted = set(kinds or ())
        return [e for e in self.entries.values() if wanted & set(e.produced_kinds)]

    def consumers_of(self, kind: str) -> list:
        found = []
        for entry in self.entries.values():
            for key, spec in entry.inputs.items():
                if kind in (spec.get("kinds") or []):
                    found.append((entry, key))
        return found


def unknown_entry_message(entry_id: str, catalog: Catalog) -> str:
    close = difflib.get_close_matches(str(entry_id), list(catalog.entries), n=1, cutoff=0.6)
    hint = f"; did you mean {close[0]}?" if close else ""
    return f'unknown catalog entry "{entry_id}"{hint} List: pai edh catalog'


def _version(text: Any) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", str(text or ""))[:3]) or (0,)


def parse_catalog(data: Any, source: str) -> Catalog:
    if not isinstance(data, Mapping) or data.get("schema") != LOCK_SCHEMA:
        raise BatchFailure(EXIT_USAGE, f"{source} is not a job catalog lock (schema {LOCK_SCHEMA})",
                           hint="Write it with: pai edh catalog compile")
    needed = data.get("min_cli_version")
    if needed and _version(needed) > _version(__version__):
        raise BatchFailure(EXIT_USAGE, f"this catalog needs pai {needed} or later (you have {__version__}): update "
                                       "your checkout.")
    return Catalog(data, source)


def lock_path(settings) -> Path:
    """PAI_EDH_CATALOG_LOCK, else ``edh.catalog.lock`` (relative to the checkout), else the built-in lock (the same
    search path as ``pai.edh.catalog.sources``)."""
    from_env = (os.environ.get("PAI_EDH_CATALOG_LOCK") or "").strip()
    if from_env:
        return Path(os.path.expanduser(from_env))
    configured = team_block(settings, "catalog").get("lock")
    root = checkout_root()
    if configured:
        path = Path(os.path.expanduser(str(configured)))
        return path if path.is_absolute() or root is None else root / path
    if root is None:
        raise BatchFailure(EXIT_USAGE, "no job catalog here: run pai inside a PAI checkout, or set edh.catalog.lock")
    return root / DEFAULT_LOCK


def load_catalog(obj: dict, settings=None) -> Catalog:
    """The catalog of this command: ``obj["catalog_lock"]`` (a path, a lock dict or a Catalog; tools and tests),
    else ``edh.catalog.lock``, else ``edh-on-aws/catalog/catalog.lock.json`` of the checkout. Cached in ``obj``."""
    cached = obj.get("job_catalog")
    if isinstance(cached, Catalog):
        return cached
    given = obj.get("catalog_lock") or obj.get("lock") or obj.get("lock_path")  # the local-run module's keys too
    if isinstance(given, Catalog):
        catalog = given
    elif isinstance(given, Mapping):
        catalog = parse_catalog(given, "the given catalog lock")
    else:
        path = Path(given) if given else lock_path(settings)
        try:
            if path.stat().st_size > MAX_LOCK_BYTES:
                raise BatchFailure(EXIT_USAGE, f"{path.name} is larger than {MAX_LOCK_BYTES} bytes")
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise BatchFailure(EXIT_USAGE, f"no job catalog lock at {path}",
                               hint="Write it with `pai edh catalog compile`, or point edh.catalog.lock at your "
                                    "team's lock.") from None
        except OSError as exc:
            raise BatchFailure(EXIT_USAGE, f"cannot read the job catalog lock {path}: {exc.strerror}") from None
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise BatchFailure(EXIT_USAGE, f"{path.name} is not valid JSON ({exc})",
                               hint="Write it again with: pai edh catalog compile") from None
        catalog = parse_catalog(data, str(path))
    obj["job_catalog"] = catalog
    return catalog


# =============================================================================================================
# Values: settings, presets, rules
# =============================================================================================================

def setting_flag(key: str, spec: Mapping) -> str:
    return str(spec.get("flag") or "--" + key.replace("_", "-"))


def _bool(raw: Any, label: str) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise BatchFailure(EXIT_USAGE, f"{label}: {raw!r} is not a boolean (true or false)")


def _bound(value, spec: Mapping, label: str, convert) -> None:
    for side in ("min", "max"):
        limit = spec.get(side)
        if limit is None or isinstance(limit, bool):
            continue
        try:
            limit_value = convert(limit)
        except (ValueError, InvalidOperation, BatchFailure):
            continue
        if (side == "min" and value < limit_value) or (side == "max" and value > limit_value):
            raise BatchFailure(EXIT_USAGE, f"{label}: {value} is not in the range "
                                           f"{spec.get('min', '')}<=x<={spec.get('max', '')}")


def render_value(spec: Mapping, raw: Any, label: str) -> str:
    """The environment string of one setting value, checked against the setting's type and constraints."""
    kind = spec.get("type") or "string"
    if raw is None:
        raise BatchFailure(EXIT_USAGE, f"{label} needs a value")
    if isinstance(raw, bool) and kind != "boolean":
        raise BatchFailure(EXIT_USAGE, f"{label}: {raw!r} is not a {kind}")
    if not isinstance(raw, bool) and looks_secret(str(raw)):  # before any message that would echo the value
        raise BatchFailure(EXIT_USAGE, f"{label}: the value looks like a secret. Settings are visible in EDH's logs and "
                                       "in the job description; a secret reaches a job only through its definition's "
                                       "secret reference, set by the PAI administrator")
    if kind == "integer":
        text = str(raw).strip()
        if not re.fullmatch(r"-?[0-9]+", text):
            raise BatchFailure(EXIT_USAGE, f"{label}: {raw!r} is not an integer")
        value = int(text)
        _bound(value, spec, label, int)
        return str(value)
    if kind == "number":
        text = str(raw).strip()
        if not _NUMBER.match(text):
            raise BatchFailure(EXIT_USAGE, f"{label}: {raw!r} is not a decimal number")
        _bound(Decimal(text), spec, label, lambda v: Decimal(str(v)))
        return text
    if kind == "boolean":
        value = _bool(raw, label)
        if (spec.get("format") or "01") == "truefalse":
            return "true" if value else "false"
        return "1" if value else "0"
    if kind == "duration":
        value = duration_s(raw, label, "s")
        _bound(value, spec, label, lambda v: duration_s(v, label, "s"))
        return str(value)
    text = str(raw)
    if _CONTROL.search(text):
        raise BatchFailure(EXIT_USAGE, f"{label}: control characters are not allowed")
    if kind == "enum":
        choices = [str(c) for c in spec.get("choices") or []]
        if text not in choices:
            raise BatchFailure(EXIT_USAGE, f"{label}: {text!r} is not one of {', '.join(choices)}")
    elif kind in ("s3-uri", "s3-prefix"):
        parts = split_s3(text)
        if parts is None or not parts[1]:
            raise BatchFailure(EXIT_USAGE, f"{label}: {text!r} is not an s3://bucket/key URI")
        if kind == "s3-prefix" and not text.endswith("/"):
            raise BatchFailure(EXIT_USAGE, f"{label}: an S3 prefix ends with '/' ({text}/)")
    elif kind == "sha256":
        if not _SHA256.match(text):
            raise BatchFailure(EXIT_USAGE, f"{label}: expected 64 lowercase hex characters")
    else:
        limit = spec.get("max_length") or 2048
        if len(text) > int(limit):
            raise BatchFailure(EXIT_USAGE, f"{label}: longer than {limit} characters")
        pattern = spec.get("pattern")
        if pattern:
            try:
                matched = re.fullmatch(str(pattern), text)
            except re.error:
                matched = True  # the compiler validated the pattern; never block on an engine difference
            if not matched:
                raise BatchFailure(EXIT_USAGE, f"{label}: {text!r} does not match {pattern}")
    return text


def resolve_values(entry: Entry, preset: str, sets, flags: Mapping, *, interactive: bool) -> dict:
    """Setting key -> rendered value: defaults, then the preset, then ``--set``, then the setting flags."""
    specs = entry.settings
    if preset not in entry.presets:
        raise BatchFailure(EXIT_USAGE, f"{entry.id} has no preset {preset!r} (presets: {', '.join(entry.presets)})")
    raw: dict[str, Any] = {k: s["default"] for k, s in specs.items() if "default" in s and s["default"] is not None}
    labels = {k: setting_flag(k, s) for k, s in specs.items()}
    for key, value in ((entry.presets[preset].get("settings") or {})).items():
        if key in specs:
            raw[key] = value
            labels[key] = f"preset {preset}: {key}"
    for key, value in sets.items():
        raw[key] = value
        labels[key] = f"--set {key}"
    for key, value in flags.items():
        if value is not None and key in specs:
            raw[key] = value
            labels[key] = setting_flag(key, specs[key])
    values = {}
    for key, spec in specs.items():
        if key not in raw:
            if spec.get("required"):
                if not interactive:
                    raise BatchFailure(EXIT_USAGE, f"{entry.id} needs {setting_flag(key, spec)} ({entry.setting_help(key)})")
                raw[key] = click.prompt(f"{setting_flag(key, spec)} ({entry.setting_help(key) or key})", err=True)
            else:
                continue
        values[key] = render_value(spec, raw[key], labels.get(key, key))
    return values


def parse_sets(entry: Entry, pairs) -> tuple:
    """``--set KEY=VALUE``: (settings, inputs) by catalog key."""
    settings_, inputs_ = {}, {}
    for pair in pairs or ():
        key, sep, value = str(pair).partition("=")
        key = key.strip()
        if not sep or not key:
            raise BatchFailure(EXIT_USAGE, f"--set {pair!r}: use KEY=VALUE with a catalog setting key")
        if key in entry.settings:
            settings_[key] = value
        elif key in entry.inputs:
            inputs_[key] = value
        else:
            known = ", ".join(list(entry.settings) + list(entry.inputs)) or "none"
            raise BatchFailure(EXIT_USAGE, f"--set {key}: {entry.id} has no setting or input {key!r} (known: {known})")
    return settings_, inputs_


def check_rules(entry: Entry, values: Mapping, gpus: int) -> None:
    """The entry's closed rule vocabulary over the final values (``same-bucket`` is checked with the inputs)."""
    def present(key):
        return values.get(key) not in (None, "", "0", "false")

    for rule in entry.rules:
        name = rule.get("rule")
        message = rule.get("message")
        if name == "divisible":
            setting, by = rule.get("setting"), rule.get("by")
            try:
                value = int(values[setting]) if setting in values else None
                divisor = gpus if by == "gpus" else (int(values[by]) if by in values else None)
            except (TypeError, ValueError):
                continue
            if value is not None and divisor and value % divisor:
                raise BatchFailure(EXIT_USAGE, message or f"{setting} must be divisible by {by} ({divisor})")
        elif name in ("all-or-none", "at-most-one", "at-least-one"):
            keys = [k for k in rule.get("settings") or []]
            count = sum(1 for k in keys if present(k))
            broken = ((name == "all-or-none" and 0 < count < len(keys)) or (name == "at-most-one" and count > 1)
                      or (name == "at-least-one" and count == 0))
            if broken:
                raise BatchFailure(EXIT_USAGE, message or f"{name}: {', '.join(keys)}")
        elif name == "requires-gpus":
            setting = rule.get("setting")
            spec = entry.settings.get(setting) or {}
            try:
                wanted = render_value(spec, rule.get("equals"), setting)
            except BatchFailure:
                continue
            if values.get(setting) == wanted and gpus < int(rule.get("min") or 1):
                raise BatchFailure(EXIT_USAGE, message or f"{setting} needs {rule.get('min')} GPUs")


def resolve_max_runtime(entry: Entry, preset: str, text: str | None, allow_long: bool) -> int:
    preset_s = entry.preset_runtime_s(preset)
    cap_s = entry.cap_s
    value = preset_s if text is None else duration_s(text, "--max-runtime", "s")
    if value < MIN_RUNTIME_SECONDS:
        raise BatchFailure(EXIT_USAGE, f"--max-runtime must be at least {MIN_RUNTIME_SECONDS} seconds")
    if value > cap_s:
        raise BatchFailure(EXIT_USAGE, f"--max-runtime {human_duration(value)} is above the {human_duration(cap_s)} "
                                       f"limit of {entry.id}")
    if value > preset_s and not allow_long:
        raise BatchFailure(EXIT_USAGE, f"--max-runtime {human_duration(value)} is above the {preset} preset's "
                                       f"{human_duration(preset_s)}: add --allow-long (never above the "
                                       f"{human_duration(cap_s)} limit)")
    return value


def new_run_id(entry_id: str, taken=lambda run_id: False) -> str:
    for _ in range(50):
        now = _now()
        run_id = f"{entry_id}-{now:%y%m%d}-{now:%H%M%S}-{_random_hex()}"
        if not taken(run_id):
            return run_id
    raise BatchFailure(EXIT_CONFLICT, "could not assign a free run id; try again")


def check_run_name(name: str) -> str:
    if not RUN_ID_RE.match(name or ""):
        raise BatchFailure(EXIT_USAGE, "--name must use lowercase letters, digits and '-', start and end with a letter "
                                       "or digit, and be at most 51 characters")
    return name


def check_label(label: str | None) -> str | None:
    if label is None:
        return None
    label = " ".join(str(label).split())
    if len(label) > 40 or _CONTROL.search(label) or looks_secret(label):
        raise BatchFailure(EXIT_USAGE, "--label is a short note (at most 40 characters) and never confidential")
    return label or None


# =============================================================================================================
# Readiness (at most three EDH reads, cached for 60 s)
# =============================================================================================================

@dataclass
class BackendState:
    backend: str
    state: str
    reason: str | None = None
    fix: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.state in READY

    def view(self) -> dict:
        return {"state": self.state, "reason": self.reason, "fix": self.fix,
                **{k: v for k, v in self.detail.items() if k not in ("env", "contract_json")}}


def _env_map(definition: Mapping) -> dict:
    return {str(e.get("name")): str(e.get("value", "")) for e in
            (definition.get("containerProperties") or {}).get("environment") or [] if isinstance(e, Mapping)}


def _contract_of(env: Mapping) -> dict | None:
    try:
        data = json.loads(env.get("PAI_RUN_CONTRACT") or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _not_deployed_fix(entry: Entry) -> str:
    off = "" if entry.enabled_by_default else "add it to catalog_enabled (it is off by default), "
    return (f"The PAI administrator deploys it: {off}lock its image (pai edh admin catalog images --build "
            "--write-lock), then terraform -chdir=edh-on-aws/infra apply. Docs: edh-on-aws/docs/training-jobs.md"
            "#deploy-an-entry")


def _definition_problems(definition: Mapping) -> list:
    problems = []
    name, revision = definition.get("jobDefinitionName"), definition.get("revision")
    arn = str(definition.get("jobDefinitionArn") or "")
    if not isinstance(revision, int) or not arn.endswith(f":job-definition/{name}:{revision}"):
        problems.append("it is listed without its revision ARN")
    image = str((definition.get("containerProperties") or {}).get("image") or "")
    if "@sha256:" not in image:
        problems.append("its image is not pinned by digest")
    if not (definition.get("timeout") or {}).get("attemptDurationSeconds"):
        problems.append("it has no timeout")
    if definition.get("type") not in (None, "container") or definition.get("nodeProperties"):
        problems.append("it is not a single-node container definition")
    return problems


def batch_state(entry: Entry, definitions: list, queues: Mapping, settings, *, disabled: set = frozenset(),
                error: BackendState | None = None) -> BackendState:
    if not entry.declares("batch"):
        return BackendState("batch", NOT_DECLARED)
    if error is not None:
        return BackendState("batch", error.state, error.reason, error.fix)
    mine = [d for d in definitions if (d.get("tags") or {}).get("pai:workload") == entry.id
            and str((d.get("tags") or {}).get("pai:protected", "")).lower() == "true"
            and d.get("status", "ACTIVE") == "ACTIVE"]
    if not mine:
        return BackendState("batch", "not-deployed", f"{entry.id} has no visible definition", _not_deployed_fix(entry))
    names = sorted({str(d.get("jobDefinitionName")) for d in mine})
    if len(names) > 1:  # the same choice as local runs make: <prefix><id>, else the one name that ends in -<id>
        prefix = batch._batch_setting(settings, "name_prefix")
        chosen = [n for n in names if prefix and n == f"{prefix}{entry.id}"] or [
            n for n in names if n.endswith(f"-{entry.id}")]
        if len(chosen) != 1:
            return BackendState("batch", "not-deployed", f"several definitions serve {entry.id} ({', '.join(names)})",
                                "Set edh.batch.namePrefix to the deployment's prefix (for example pai-<env>-).")
        mine = [d for d in mine if d.get("jobDefinitionName") == chosen[0]]
    definition = max(mine, key=lambda d: d.get("revision") if isinstance(d.get("revision"), int) else -1)
    problems = _definition_problems(definition)
    name = definition.get("jobDefinitionName")
    if problems:
        return BackendState("batch", "not-deployed", f"the deployed {name} is not usable: {'; '.join(problems)}",
                            "The PAI administrator re-applies edh-on-aws/infra.")
    env = _env_map(definition)
    contract = _contract_of(env)
    deployed_contract = "v1" if contract else "none"
    tags = definition.get("tags") or {}
    queue_name = tags.get("pai:queue")
    container = definition.get("containerProperties") or {}
    detail = {
        "definition": name, "revision": definition.get("revision"), "definition_arn": definition.get("jobDefinitionArn"),
        "queue": queue_name, "instance_type": tags.get("pai:instance-type"),
        "region": batch._arn_region(definition.get("jobDefinitionArn")) or getattr(settings, "region", None),
        "image": container.get("image"), "contract": deployed_contract, "marker": env.get("PAI_CATALOG"),
        "timeout_seconds": (definition.get("timeout") or {}).get("attemptDurationSeconds"),
        "attempts": (definition.get("retryStrategy") or {}).get("attempts") or 1,
        "log_group": ((container.get("logConfiguration") or {}).get("options") or {}).get("awslogs-group"),
        "env": env, "contract_json": contract,
    }
    if entry.contract == "v1" and deployed_contract == "none" and entry.requires_contract:
        return BackendState("batch", "not-deployed",
                            f"{entry.id} needs the run contract on Batch, and its locked image has none",
                            "The PAI administrator runs pai edh admin catalog images --build --write-lock, then "
                            "applies edh-on-aws/infra.", detail)
    if not queue_name or queue_name not in queues:
        if queue_name in disabled:
            return BackendState("batch", "disabled", f"its queue {queue_name} is DISABLED (the front door's switch)",
                                "Ask the PAI administrator, who disabled it.", detail)
        return BackendState("batch", "not-visible", f"its queue {queue_name or '(none)'} is not visible to this EDH "
                                                    "cluster", "The PAI administrator re-applies edh-on-aws/infra.",
                            detail)
    try:
        batch.check_compatible(queues[queue_name], definition)
    except BatchFailure as failure:
        return BackendState("batch", "not-visible", failure.message, "The PAI administrator re-applies edh-on-aws/infra.",
                            detail)
    if entry.contract == "v1" and deployed_contract == "none":
        return BackendState("batch", "ready (legacy)", "the deployed image has no run contract: outputs are kept for "
                                                       "CLI runs only, and logs need AWS credentials",
                            "The PAI administrator layers it: pai edh admin catalog images --build --write-lock, "
                            "then applies.", detail)
    if detail["marker"] != entry.marker:
        return BackendState("batch", "ready (drift)", f"the deployed entry is {detail['marker'] or 'unmarked'}, this "
                                                      f"checkout is {entry.marker}",
                            "The PAI administrator applies edh-on-aws/infra, or update your checkout.", detail)
    return BackendState("batch", "ready", None, None, detail)


def eks_backend():
    """``pai.edh.eks_backend`` when it is installed and offers every function of ``EKS_INTERFACE``, else None."""
    try:
        from pai.edh import eks_backend as module  # lazy: owned by the EKS front door
    except ImportError:
        return None
    return module if all(callable(getattr(module, name, None)) for name in EKS_INTERFACE) else None


def _listing_error(backend: str, exc: Exception) -> BackendState:
    if isinstance(exc, EdhFeatureUnavailable):
        page = "AWS Batch" if backend == "batch" else "Amazon EKS"
        return BackendState(backend, "not-allowed", f"your EDH user may not use EDH's {page} pages",
                            "An AllowedUsers overlay restricts them (one-time setup step OP-C5); on a PAI-dedicated "
                            "cluster the one-time setup leaves it unset.")
    return BackendState(backend, "not-allowed", "your EDH token cannot call the front-door paths",
                        "Run pai edh login, which creates a token with the current scope.")


def _cache_path(settings) -> Path:
    cluster = getattr(settings, "cluster_id", None) or "default"
    return state_dir() / "cache" / f"catalog-{re.sub(r'[^A-Za-z0-9_-]', '_', cluster)}.json"


def read_cache(settings, catalog: Catalog) -> dict | None:
    data = _read_private(_cache_path(settings))
    if not isinstance(data, dict) or data.get("catalog_digest") != catalog.digest:
        return None
    if data.get("endpoint") != getattr(settings, "endpoint", None):
        return None
    age = time.time() - float(data.get("time") or 0)
    if not 0 <= age <= CACHE_SECONDS:
        return None
    try:
        return {"time": data.get("time"),
                "states": {eid: {b: BackendState(**s) for b, s in per.items()} for eid, per in data["states"].items()}}
    except (TypeError, KeyError, AttributeError):
        return None


def write_cache(settings, catalog: Catalog, states: Mapping) -> None:
    try:
        _write_private(_cache_path(settings), {
            "catalog_digest": catalog.digest, "endpoint": getattr(settings, "endpoint", None), "time": time.time(),
            "states": {eid: {b: asdict(s) for b, s in per.items()} for eid, per in states.items()}})
    except OSError:
        pass  # a cache that cannot be written only costs the next command three reads


def discover(ctx, settings, client, catalog: Catalog, out, *, fresh: bool = True, cluster: str | None = None,
             write: bool = True) -> dict:
    """``{entry_id: {"batch": BackendState, "eks": BackendState}}`` for every entry of the catalog.

    Batch: ``GET job_definition?status=ACTIVE`` and ``GET job_queue`` (a named queue lookup only to tell a DISABLED
    queue apart). EKS: ``eks_backend.entry_readiness`` (one ``list_clusters``). Not-logged-in and transport errors
    propagate; a feature-flag or scope refusal makes that backend "not-allowed".
    """
    if not fresh and cluster is None:
        cached = read_cache(settings, catalog)
        if cached is not None:
            return cached["states"]
    entries = list(catalog.entries.values())
    states: dict = {e.id: {} for e in entries}
    if any(e.declares("batch") for e in entries):
        error, definitions, queues, disabled = None, [], {}, set()
        try:
            definitions = batch.visible_definitions(client)
            queues = {q.get("jobQueueName"): q for q in batch.visible_queues(client)}
        except EdhNotLoggedIn:
            raise
        except (EdhFeatureUnavailable, EdhAuthError) as exc:
            error = _listing_error("batch", exc)
        if error is None:
            wanted = {(d.get("tags") or {}).get("pai:queue") for d in definitions
                      if (d.get("tags") or {}).get("pai:workload") in catalog.entries}
            for name in sorted(q for q in wanted if q and q not in queues):
                try:
                    named = batch._list_of(client.request("GET", f"{batch.API}/job_queue", params={"job_queue": name}),
                                           "job queues")
                except EdhError:
                    named = []
                if any(q.get("jobQueueName") == name and q.get("state") == "DISABLED" for q in named):
                    disabled.add(name)
        for entry in entries:
            states[entry.id]["batch"] = batch_state(entry, definitions, queues, settings, disabled=disabled,
                                                    error=error)
    else:
        for entry in entries:
            states[entry.id]["batch"] = BackendState("batch", NOT_DECLARED)
    eks_entries = {e.id: {"digest": e.digest, "marker": e.marker, "gpus": e.gpus,
                          "pool": (e.backends.get("eks") or {}).get("pool")} for e in entries if e.declares("eks")}
    module = eks_backend() if eks_entries else None
    eks_result: dict = {}
    eks_error = None
    if eks_entries and module is None:
        eks_error = BackendState("eks", "not-deployed", "this pai CLI has no EKS front-door support installed",
                                 "Update pai; the EKS front door is offered once the PAI administrator deploys it.")
    elif eks_entries:
        try:
            eks_result = module.entry_readiness(client, settings, eks_entries, cluster=cluster) or {}
        except EdhNotLoggedIn:
            raise
        except (EdhFeatureUnavailable, EdhAuthError) as exc:
            eks_error = _listing_error("eks", exc)
        except EdhError as exc:
            eks_error = BackendState("eks", "unreachable", f"EDH's EKS listing failed ({exc.message})",
                                     "Try again later; one unreachable cluster fails EDH's whole listing.")
    for entry in entries:
        if not entry.declares("eks"):
            states[entry.id]["eks"] = BackendState("eks", NOT_DECLARED)
        elif eks_error is not None:
            states[entry.id]["eks"] = BackendState("eks", eks_error.state, eks_error.reason, eks_error.fix)
        else:
            found = dict(eks_result.get(entry.id) or {})
            state = str(found.pop("state", None) or "not-deployed")
            reason, fix = found.pop("reason", None), found.pop("fix", None)
            if state == "not-deployed" and not reason:
                reason = "no visible EKS cluster offers this entry"
                fix = (f"The PAI administrator enables {entry.id} and re-applies edh-on-aws/eks for that cluster; then "
                       "pai edh init --refresh.")
            states[entry.id]["eks"] = BackendState("eks", state, reason, fix, found)
    if cluster is None and write:
        write_cache(settings, catalog, states)
    return states


def outputs_bucket(state: BackendState, settings) -> str | None:
    contract = state.detail.get("contract_json") or {}
    return (((contract.get("outputs") or {}).get("bucket") if isinstance(contract, Mapping) else None)
            or state.detail.get("outputs_bucket") or team_block(settings, "runs").get("outputs_bucket"))


def records_uri(state: BackendState | None, settings) -> str | None:
    contract = (state.detail.get("contract_json") or {}) if state else {}
    uri = contract.get("records") if isinstance(contract, Mapping) else None
    uri = uri or (state.detail.get("records") if state else None)
    if not uri:
        bucket = team_block(settings, "runs").get("records_bucket")
        uri = f"s3://{bucket}/v1" if bucket else None
    return str(uri).rstrip("/") if uri else None


def expires_on(created: datetime | None, settings) -> str | None:
    try:
        days = int(team_block(settings, "runs").get("outputs_expire_days") or DEFAULT_OUTPUTS_EXPIRE_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_OUTPUTS_EXPIRE_DAYS
    return (created + timedelta(days=days)).strftime("%Y-%m-%d") if created else None


def choose_backend(entry: Entry, per: Mapping, requested: str, all_states: Mapping, catalog: Catalog | None = None,
                   *, only: str | None = None) -> tuple:
    """``(backend, BackendState)``: an explicit backend must be ready; ``auto`` takes the first ready backend of the
    entry's preference order (``only`` narrows it, for example to Batch when the run waits for a Batch job).

    Not ready anywhere: exit 4 with each backend's reason and fix, or exit 3 when EDH refused the token or the user
    (a feature-flag overlay or an old token scope); a ready entry of the same category is suggested.
    """
    if requested in BACKENDS:
        if not entry.declares(requested):
            raise BatchFailure(EXIT_NOT_FOUND, f"{entry.id} has no {requested} backend (it offers "
                                               f"{', '.join(entry.preferred) or 'none'})")
        if only and requested != only:
            raise BatchFailure(EXIT_USAGE, "this run waits for an unfinished Batch run, and that dependency exists only "
                                           "inside AWS Batch: use --backend batch, or wait for the run to finish")
        chosen = per[requested]
        if not chosen.ready:
            code = EXIT_AUTH if chosen.state == "not-allowed" else EXIT_NOT_FOUND
            raise BatchFailure(code, f"{entry.id} is {chosen.state} on {requested}: {chosen.reason}", hint=chosen.fix)
        return requested, chosen
    order = [only] if only else entry.preferred
    for backend in order:
        if per.get(backend) is not None and per[backend].ready:
            return backend, per[backend]
    considered = [b for b in order if b in per]
    reasons = "; ".join(f"{b}: {per[b].state}" + (f" ({per[b].reason})" if per[b].reason else "") for b in considered)
    first_fix: dict = {}
    for b in considered:
        if per[b].fix and per[b].fix not in first_fix:
            first_fix[per[b].fix] = b
    fixes = " · ".join(f"{b}: {fix}" for fix, b in first_fix.items())
    same = [e for e, s in all_states.items() if e != entry.id and any(x.ready for x in s.values())
            and (catalog is None or (catalog.entries.get(e) and catalog.entries[e].category == entry.category))]
    hint = fixes
    local = entry.backends.get("local")
    if not only and isinstance(local, Mapping) and local.get("supported", True) and local_module() is not None:
        hint = (hint + " · " if hint else "") + "Or now, on this machine: --local."
    if same:
        first = sorted(same)[0]
        ready_on = next(b for b in BACKENDS if b in all_states[first] and all_states[first][b].ready)
        hint = (hint + " " if hint else "") + f"Did you mean {first} (ready on {ready_on})?"
    refused = any(per[b].state == "not-allowed" for b in considered)
    raise BatchFailure(EXIT_AUTH if refused else EXIT_NOT_FOUND,
                       f"{entry.id} is not ready on {'Batch' if only == 'batch' else 'any backend'} "
                       f"({reasons or 'none declared'})", hint=hint or None)


# =============================================================================================================
# Inputs
# =============================================================================================================

def _scope_location(catalog: Catalog, name: str, bucket_known: str | None) -> tuple:
    scope = catalog.scopes.get(name) or {}
    bucket = str(scope.get("bucket") or "")
    if bucket == "{outputs.bucket}":
        bucket = bucket_known or ""
    elif _PLACEHOLDER.match(bucket):
        bucket = ""  # a deploy-time value the CLI cannot see; the job role enforces it
    return bucket or None, str(scope.get("prefix") or "")


def check_input_location(catalog: Catalog, entry: Entry, key: str, spec: Mapping, uri: str,
                         outputs: str | None, out, models: str | None = None) -> None:
    """The URI must lie in one of the input's read scopes, or in the outputs folder of a producer of its kinds (in
    the outputs bucket, or a copy kept in the models bucket); the job's role allows nothing else."""
    scopes, kinds = spec.get("scopes") or [], spec.get("kinds") or []
    if not scopes and not kinds:
        return
    bucket, object_key = split_s3(uri) or (None, "")
    flag = setting_flag(key, spec)
    allowed = []
    for name in scopes:
        scope_bucket, prefix = _scope_location(catalog, name, outputs)
        if object_key.startswith(prefix) and scope_bucket in (None, bucket):
            if scope_bucket is None:
                out.warn(f"{flag}: the bucket of scope {name} is a deployment value this CLI cannot see; the job's role "
                         "checks it")
            return
        allowed.append(f"{name}: s3://{scope_bucket or '<bucket>'}/{prefix}")
    same_bucket = any(r.get("rule") == "same-bucket" and r.get("input") == key for r in entry.rules)
    buckets = {outputs} | ({models} if models and not same_bucket else set())
    for producer in catalog.producers_of(kinds):
        prefix = f"{OUTPUTS_ROOT}{producer.id}/"
        if object_key.startswith(prefix) and (outputs is None or bucket in buckets):
            return
        allowed.append(f"{producer.id} outputs: s3://{outputs or '<outputs-bucket>'}/{prefix}")
    raise BatchFailure(EXIT_USAGE, f"{flag} {uri} is outside the read scopes of {entry.id} "
                                   f"({'; '.join(allowed) or 'none'})",
                       hint="The PAI administrator adds a scope (catalog_s3_scopes) and applies edh-on-aws/infra.")


def _input_env(spec: Mapping, uri: str) -> dict:
    if spec.get("format") == "bucket-prefix":
        bucket, key = split_s3(uri) or ("", "")
        return {str(spec["env_bucket"]): bucket, str(spec["env_prefix"]): key}
    return {str(spec["env"]): uri}


def _render_attribute(template: str, settings_values: Mapping) -> str | None:
    def sub(match):
        key = match.group(1)
        if key not in settings_values:
            raise KeyError(key)
        return str(settings_values[key])

    try:
        return re.sub(r"\{settings\.([a-z][a-z0-9_]*)\}", sub, str(template))
    except KeyError:
        return None


def producer_attributes(catalog: Catalog, ref, kinds) -> dict | None:
    """The producer run's attributes for the accepted kinds, from its record's settings (or its job's environment)."""
    producer = catalog.entries.get(ref.entry_id)
    if producer is None:
        return None
    values = dict((ref.record or {}).get("settings") or {})
    if not values and ref.job:
        env = {e.get("name"): e.get("value") for e in (ref.job.get("container") or {}).get("environment") or []}
        values = {k: env[s["env"]] for k, s in producer.settings.items() if s.get("env") in env}
    for item in producer.produces:
        if item.get("kind") in kinds:
            attributes = {}
            for name, template in (item.get("attributes") or {}).items():
                rendered = _render_attribute(template, values)
                if rendered is None:
                    return None
                attributes[name] = rendered
            return attributes
    return None


TERMINAL_FAILED = ("failed", "timed-out", "cancelled", "lost")


def _bind_run(ctx, out, settings, client, catalog: Catalog, entry: Entry, key: str, spec: Mapping, value: str,
              outputs: str, models: str | None) -> tuple:
    """``(uri, ref, dependency job id or None)`` for an input bound to a producer run."""
    from pai.edh import cmd_runs  # lazy: cmd_runs imports this module

    flag = setting_flag(key, spec)
    ref = cmd_runs.resolve_run(ctx, settings, client, catalog, value, succeeded_only=value.startswith("@last:"),
                               cloud_only=True)
    if ref.backend == "local":
        raise BatchFailure(EXIT_USAGE, f"{flag} {ref.run_id} ran on this machine, so its outputs are not in S3: bind it "
                                       "to a local run (--local), or pass an S3 URI")
    kinds = spec.get("kinds") or []
    producer = catalog.entries.get(ref.entry_id)
    if producer is None or not set(kinds) & set(producer.produced_kinds):
        produced = ", ".join(producer.produced_kinds) if producer else "nothing this catalog knows"
        raise BatchFailure(EXIT_USAGE, f"{flag} expects {' or '.join(kinds) or 'an S3 URI'}; run {ref.run_id} of "
                                       f"{ref.entry_id} produces {produced or 'no artifact kind'}")
    if ref.state in TERMINAL_FAILED:
        raise BatchFailure(EXIT_USAGE, f"{flag} {ref.run_id} ended {ref.state}: its outputs exist only under partial/. "
                                       "Bind a run that succeeded.")
    dependency = None
    if ref.state != "succeeded":
        if ref.backend != "batch" or not ref.job_id:
            raise BatchFailure(EXIT_USAGE, f"{flag} {ref.run_id} has not finished ({ref.state or 'state unknown'}); "
                                           "only an unfinished Batch run can be waited for: wait, or use a pipeline")
        dependency = ref.job_id
    uri = f"s3://{outputs}/{OUTPUTS_ROOT}{ref.entry_id}/{ref.run_id}/"
    expiry = expires_on(ref.created_at, settings)
    if ref.state == "succeeded" and expiry and expiry < _now().strftime("%Y-%m-%d"):
        kept = (ref.record or {}).get("kept") or {}
        same_bucket = any(r.get("rule") == "same-bucket" and r.get("input") == key for r in entry.rules)
        if kept.get("uri") and not same_bucket:
            uri = str(kept["uri"])
        else:
            raise BatchFailure(EXIT_NOT_FOUND, f"the outputs of run {ref.run_id} expired on {expiry}"
                                               + (" (and this input cannot read kept copies)" if same_bucket else ""),
                               hint="Keep the outputs that matter with `pai edh runs keep <run>` before they expire.")
    attributes = producer_attributes(catalog, ref, kinds)
    for requirement in spec.get("require") or []:
        name = requirement.get("attribute")
        got = (attributes or {}).get(name)
        if got is None:
            out.warn(f"{flag}: cannot read the {name} of run {ref.run_id}; the job checks it again")
            continue
        ok = (got == str(requirement["equals"])) if "equals" in requirement else bool(
            re.fullmatch(str(requirement.get("matches")), got))
        if not ok:
            wanted = requirement.get("equals", requirement.get("matches"))
            text = f"{flag} expects a {'/'.join(kinds)} with {name} {wanted}; run {ref.run_id} trained {name} {got}."
            if requirement.get("severity") == "warning":
                out.warn(text)
            else:
                raise BatchFailure(EXIT_USAGE, text)
    return uri, ref, dependency


def _producer_input(catalog: Catalog, ref, name: str) -> str | None:
    """An input value of a producer run: from its record, else from its job's environment."""
    uri = (((ref.record or {}).get("inputs") or {}).get(name) or {}).get("uri")
    if uri:
        return str(uri)
    producer = catalog.entries.get(ref.entry_id)
    spec = (producer.inputs.get(name) if producer else None) or {}
    env = {e.get("name"): e.get("value") for e in ((ref.job or {}).get("container") or {}).get("environment") or []}
    if spec.get("format") == "bucket-prefix":
        bucket, prefix = env.get(spec.get("env_bucket")), env.get(spec.get("env_prefix"))
        return f"s3://{bucket}/{prefix}" if bucket and prefix is not None else None
    return env.get(spec.get("env")) if spec.get("env") else None


def _derive(catalog: Catalog, template: str, refs: Mapping) -> str | None:
    match = re.match(r"^\{producer\.([a-z][a-z0-9_]*)\.inputs\.([a-z][a-z0-9_]*)\}(.*)$", str(template))
    if not match or match.group(1) not in refs:
        return None
    base = _producer_input(catalog, refs[match.group(1)], match.group(2))
    return f"{base}{match.group(3)}" if base else None


def bind_inputs(ctx, out, settings, client, catalog: Catalog, entry: Entry, raw: Mapping, state: BackendState | None,
                *, interactive: bool) -> tuple:
    """``(bound, dependencies, parents)``. A value is an S3 URI or a RUN (run id, ``@last:<entry>``, job id).

    A producer run must have succeeded, or be an unfinished Batch run that this run then waits for; failed runs
    are refused (their outputs exist only under ``partial/``). Defaults that are deployment values come from the
    deployed definition; derived defaults from the producer run's own inputs.
    """
    outputs = outputs_bucket(state, settings) if state is not None else team_block(settings, "runs").get("outputs_bucket")
    models = team_block(settings, "runs").get("models_bucket")
    deployed_env = (state.detail.get("env") or {}) if state is not None else {}
    bound, dependencies, parents, refs = {}, [], [], {}
    ordered = sorted(entry.inputs.items(), key=lambda item: bool(item[1].get("derive")))  # derived inputs last
    for key, spec in ordered:
        flag = setting_flag(key, spec)
        value = raw.get(key)
        if value is None and spec.get("derive"):
            value = _derive(catalog, spec["derive"], refs)
        if value is None and spec.get("default") is not None:
            default = str(spec.get("default"))
            if _PLACEHOLDER.match(default):
                deployed = deployed_env.get(str(spec.get("env") or ""))
                value = deployed if deployed and not _PLACEHOLDER.match(deployed) else None
                if value is None and state is not None and state.backend == "eks" and state.ready:
                    # The EKS front door holds the deployment's value: its admission policy sets the profile's
                    # default for a variable the Job leaves out, so the run takes it without the CLI seeing it.
                    bound[key] = {"uri": None, "from_run": None, "kind": (spec.get("kinds") or [None])[0],
                                  "env": {}, "default": "deployment"}
                    continue
            else:
                value = default
        if value is None:
            if not spec.get("required"):
                continue
            if not interactive:
                raise BatchFailure(EXIT_USAGE, f"{entry.id} needs {flag} ({entry.input_help(key) or 'an S3 URI or a run'})")
            value = click.prompt(f"{flag} (S3 URI or run)", err=True)
        value = str(value).strip()
        source = None
        if value.startswith("s3://"):
            kind = "s3-prefix" if spec.get("format") in ("s3-prefix", "bucket-prefix") else "s3-uri"
            uri = render_value({"type": kind}, value, flag)
            check_input_location(catalog, entry, key, spec, uri, outputs, out, models)
        else:
            if not outputs:
                raise BatchFailure(EXIT_NOT_FOUND, f"{flag} {value}: the outputs bucket of this deployment is unknown, "
                                                   "so a run cannot be bound",
                                   hint="Pass the run's s3:// outputs prefix, or set edh.runs.outputsBucket "
                                        "(pai edh init --refresh writes it).")
            uri, ref, dependency = _bind_run(ctx, out, settings, client, catalog, entry, key, spec, value, outputs,
                                             models)
            refs[key] = ref
            source = ref.run_id
            if ref.run_id not in parents:
                parents.append(ref.run_id)
            if dependency and dependency not in dependencies:
                dependencies.append(dependency)
        bound[key] = {"uri": uri, "from_run": source, "kind": (spec.get("kinds") or [None])[0],
                      "env": _input_env(spec, uri)}
    for rule in entry.rules:
        if rule.get("rule") == "same-bucket" and (bound.get(rule.get("input")) or {}).get("uri"):
            bucket = (split_s3(bound[rule["input"]]["uri"]) or ("",))[0]
            if outputs and bucket != outputs:
                raise BatchFailure(EXIT_USAGE, rule.get("message") or f"{rule['input']} must be in the outputs bucket")
    return {k: bound[k] for k in entry.inputs if k in bound}, dependencies, parents


# =============================================================================================================
# The request: environment, forms, price, plan
# =============================================================================================================

@dataclass
class RunRequest:
    preset: str | None = None
    sets: tuple = ()
    flags: dict = field(default_factory=dict)      # setting key -> value from the typed flags
    inputs: dict = field(default_factory=dict)     # input key -> S3 URI or RUN
    backend: str = "auto"
    cluster: str | None = None
    max_runtime: str | None = None
    allow_long: bool = False
    after: tuple = ()
    name: str | None = None
    label: str | None = None
    env_pairs: tuple = ()
    command: str | None = None
    require_current: bool = False
    rerun_of: str | None = None
    dry_run: bool = False   # a dry run writes nothing, not even the readiness cache


@dataclass
class Plan:
    entry: Entry
    run_id: str
    backend: str
    state: BackendState
    preset: str
    values: dict
    inputs: dict
    max_runtime_s: int
    attempts: int
    env: list
    form: dict
    dependencies: list
    parents: list
    price: dict
    label: str | None
    created_at: datetime
    rerun_of: str | None = None
    extra_env: list = field(default_factory=list)
    commit: str | None = None
    dirty: bool | None = None


def run_meta(run_id: str, preset: str, parents: list, label: str | None, user: str | None, submitted: datetime,
             commit: str | None = None, dirty: bool | None = None) -> str:
    """``PAI_RUN_META``: at most 1024 bytes of JSON about the request (never a secret)."""
    meta = {"v": 1, "cli": __version__, "git": commit, "dirty": dirty, "preset": preset, "parents": list(parents),
            "pipeline": None, "step": None, "label": label, "by": user, "submitted": iso(submitted)}
    text = json.dumps(meta, separators=(",", ":"))
    if len(text.encode()) > META_BUDGET_BYTES:
        raise BatchFailure(EXIT_USAGE, f"the run metadata is longer than {META_BUDGET_BYTES} bytes (too many parents "
                                       "or a long label)")
    return text


def _outputs_env(entry: Entry, run_id: str, bucket: str | None) -> list:
    """Legacy mode (an image without the run contract): the CLI renders the output variables itself."""
    templates = entry.outputs.get("env") or {}
    if not templates:
        return []
    if not bucket:
        raise BatchFailure(EXIT_NOT_FOUND, f"the deployed {entry.id} has no run contract and the outputs bucket is "
                                           "unknown, so its output variables cannot be set",
                           hint="Set edh.runs.outputsBucket (pai edh init --refresh writes it), or ask the PAI "
                                "administrator to layer the image (pai edh admin catalog images --build).")
    prefix = f"{OUTPUTS_ROOT}{entry.id}/{run_id}"
    values = {"run.id": run_id, "outputs.prefix": prefix, "outputs.uri": f"s3://{bucket}/{prefix}",
              "outputs.bucket": bucket}
    return [{"name": str(k), "value": _RUNTIME_TEMPLATE.sub(lambda m: values[m.group(1)], str(v))}
            for k, v in templates.items()]


def extra_env(entry: Entry, pairs) -> list:
    """``--env NAME=VALUE`` for entries that allow unlisted names; never reserved or secret-like names."""
    items, seen = [], set()
    declared = batch.entry_env_names(entry) | set(entry.constants)
    for pair in pairs or ():
        name, sep, value = str(pair).partition("=")
        if not sep or not ENV_NAME_RE.match(name):
            raise BatchFailure(EXIT_USAGE, f"--env {pair!r}: use NAME=VALUE with an upper-case name")
        if name.startswith(RESERVED_PREFIXES) or name in CONSTANT_ONLY or name in declared:
            raise BatchFailure(EXIT_USAGE, f"--env {name} is reserved or a setting: use the setting's flag")
        if batch._SECRET_NAME.search(name) or looks_secret(value):
            raise BatchFailure(EXIT_USAGE, f"--env {name}: looks like a secret; environment values are visible in "
                                           "EDH's logs and in the job description")
        if name in seen:
            raise BatchFailure(EXIT_USAGE, f"--env {name} is given twice")
        seen.add(name)
        items.append({"name": name, "value": value})
    return items


def build_env(entry: Entry, backend: str, run_id: str, meta: str, max_runtime_s: int, values: Mapping,
              bound: Mapping, legacy_outputs: list, extra: list) -> list:
    env = [{"name": "PAI_RUN_ID", "value": run_id}, {"name": "PAI_RUN_META", "value": meta}]
    if backend == "eks":
        env.append({"name": "PAI_EDH_PROFILE", "value": entry.id})
    env.append({"name": "PAI_EDH_TIMEOUT_SECONDS", "value": str(max_runtime_s)})
    for key, spec in entry.settings.items():
        if key in values:
            env.append({"name": str(spec["env"]), "value": values[key]})
    for key in entry.inputs:
        for name, value in (bound.get(key) or {}).get("env", {}).items():
            env.append({"name": name, "value": value})
    env.extend(legacy_outputs)
    env.extend(extra)
    names = [e["name"] for e in env]
    duplicate = {n for n in names if names.count(n) > 1}
    if duplicate:
        raise BatchFailure(EXIT_USAGE, f"environment names given twice: {', '.join(sorted(duplicate))}")
    size = len(json.dumps(env, separators=(",", ":")).encode())
    if size > ENV_BUDGET_BYTES:
        raise BatchFailure(EXIT_USAGE, f"the run's environment is {size} bytes, above the {ENV_BUDGET_BYTES}-byte "
                                       "budget: shorten the longest values")
    return env


def batch_form(run_id: str, state: BackendState, max_runtime_s: int, env: list, dependencies: list,
               command: list | None = None) -> dict:
    form = {"job_name": run_id, "job_definition": str(state.detail["definition_arn"]),
            "job_queue": str(state.detail["queue"]), "execution_timeout": str(max_runtime_s),
            "envVars": json.dumps(env, separators=(",", ":"))}
    if dependencies:
        form["job_dependencies"] = ",".join(dependencies)
    if command:
        form["overrideCommands"] = json.dumps(command, separators=(",", ":"))
    leaked = CATALOG_NEVER_SENT & set(form)
    if leaked:
        raise BatchFailure(EXIT_USAGE, f"refusing to send {sorted(leaked)}")
    return form


def cost_view(entry: Entry, preset: str, max_runtime_s: int, attempts: int, quote) -> dict:
    hourly = round(float(quote.usd), 5) if quote is not None else None
    expected_spec = (entry.presets.get(preset) or {}).get("expected") or {}
    expected_s = entry.preset_expected_s(preset)
    startup = entry.startup_s
    return {
        "hourly": hourly, "currency": "USD", "source": quote.source if quote is not None else "unknown",
        "instance_type": quote.instance_type if quote is not None else None,
        "expected": round((expected_s + startup) / 3600 * hourly, 2) if hourly and expected_s is not None else None,
        "expected_source": expected_spec.get("source"),
        "cap": round(attempts * (max_runtime_s + startup) / 3600 * hourly, 2) if hourly else None,
        "attempts": attempts, "startup_s": startup,
    }


def priced(settings, client, instance_type: str | None, region: str | None, out) -> Any:
    if not instance_type:
        out.warn("no instance type is known for this backend; continuing without a price")
        return None
    reasons: list = []
    quote = price_quote(instance_type, region, settings, client, reasons)
    if quote is None:
        out.warn(pricing.unknown_warning(instance_type, reasons))
    return quote


def plan_run(ctx, out, settings, client, catalog: Catalog, entry: Entry, request: RunRequest, *,
             interactive: bool, states: Mapping | None = None) -> Plan:
    """Steps 1 to 9 of a run: values, rules, run id, readiness, inputs, the exact form and the price."""
    preset = request.preset or entry.default_preset
    set_settings, set_inputs = parse_sets(entry, request.sets)
    values = resolve_values(entry, preset, set_settings, request.flags, interactive=interactive)
    check_rules(entry, values, entry.gpus)
    max_runtime_s = resolve_max_runtime(entry, preset, request.max_runtime, request.allow_long)
    label = check_label(request.label)
    taken = _taken_run_ids()
    run_id = check_run_name(request.name) if request.name else new_run_id(entry.id, taken)
    if request.name and taken(run_id):
        raise BatchFailure(EXIT_CONFLICT, f"run id {run_id} is already used on this computer; choose another --name")
    extra = extra_env(entry, request.env_pairs)
    if request.env_pairs and not entry.allows_unlisted_env:
        raise BatchFailure(EXIT_USAGE, f"{entry.id} does not allow --env; use its settings")
    command = None
    if request.command is not None:
        if not entry.allows_command_override:
            raise BatchFailure(EXIT_USAGE, f"{entry.id} does not allow --command")
        import shlex

        command = shlex.split(request.command)
        if not command:
            raise BatchFailure(EXIT_USAGE, "--command is empty")

    inputs_raw = {**set_inputs, **{k: v for k, v in request.inputs.items() if v is not None}}
    if states is None:
        states = discover(ctx, settings, client, catalog, out, fresh=True, cluster=request.cluster,
                          write=not request.dry_run)
    per = states.get(entry.id) or {}
    backend, state = choose_backend(entry, per, request.backend, states, catalog)
    bound, dependencies, parents = bind_inputs(ctx, out, settings, client, catalog, entry, inputs_raw, state,
                                               interactive=interactive)
    for text in request.after or ():
        from pai.edh import cmd_runs  # lazy: cmd_runs imports this module

        after = cmd_runs.resolve_run(ctx, settings, client, catalog, text)
        if after.backend != "batch" or not after.job_id:
            raise BatchFailure(EXIT_USAGE, f"--after {text}: a run can wait only for a Batch run")
        if after.state in TERMINAL_FAILED:
            raise BatchFailure(EXIT_USAGE, f"--after {text}: run {after.run_id} ended {after.state}")
        if after.job_id not in dependencies:
            dependencies.append(after.job_id)
        if after.run_id and after.run_id not in parents:
            parents.append(after.run_id)
    forced_batch = bool(dependencies) and backend != "batch"
    if forced_batch:  # a dependency exists only inside AWS Batch
        backend, state = choose_backend(entry, per, request.backend, states, catalog, only="batch")
    if len(dependencies) > MAX_DEPENDENCIES:
        raise BatchFailure(EXIT_USAGE, f"a run may wait for at most {MAX_DEPENDENCIES} runs")
    if state.state == "ready (drift)" and request.require_current:
        raise BatchFailure(EXIT_CONFLICT, f"deployed {entry.id} is {state.detail.get('marker') or 'unmarked'}, your "
                                          f"checkout is {entry.marker}: the PAI administrator applies "
                                          "edh-on-aws/infra, or drop --require-current.")
    user = batch._user(settings, client)
    created = _now()
    commit, dirty = checkout_state()
    if dirty:
        out.warn("this checkout has uncommitted changes; the run record notes it")
    meta = run_meta(run_id, preset, parents, label, user, created, commit, dirty)
    legacy = state.detail.get("contract") == "none"
    if legacy and state.state == "ready (legacy)":
        out.warn(f"the deployed {entry.id} image has no run contract: outputs are kept for CLI runs only, and logs "
                 "need AWS credentials. The PAI administrator layers it: pai edh admin catalog images --build "
                 "--write-lock, then applies.")
    legacy_outputs = _outputs_env(entry, run_id, outputs_bucket(state, settings)) if (backend == "batch" and legacy) \
        else []
    env = build_env(entry, backend, run_id, meta, max_runtime_s, values, bound, legacy_outputs, extra)
    if backend == "batch":
        attempts = int(state.detail.get("attempts") or 1)
        form = batch_form(run_id, state, max_runtime_s, env, dependencies, command)
    else:
        if user and not LABEL_VALUE_RE.match(user):
            raise BatchFailure(EXIT_USAGE, f'your EDH user name "{user}" is not a valid Kubernetes label value, which '
                                           "EDH needs for every EKS job; ask whoever administers EDH users for a name "
                                           "that starts and ends with a letter or digit.")
        clusters = state.detail.get("clusters") or []
        if not request.cluster and len(clusters) > 1:
            raise BatchFailure(EXIT_USAGE, f"several EKS clusters offer {entry.id} ({', '.join(clusters)}): pass "
                                           "--cluster")
        module = eks_backend()
        eks_spec = entry.backends.get("eks") or {}
        eks_command = entry.entrypoint.get("entrypoint") if state.detail.get("contract") == "none" else None
        attempts = 1  # the Job deadline bounds every replacement pod
        form = dict(module.build_job_form(
            cluster=state.detail.get("cluster"), namespace=state.detail.get("namespace"),
            image=state.detail.get("image"), job_name=run_id, gpus=entry.gpus, cpu=eks_spec.get("cpu"),
            memory_gib=eks_spec.get("memory_gib"), args=list(entry.entrypoint.get("cmd") or []), env=env,
            command=command or eks_command))
    quote = priced(settings, client, state.detail.get("instance_type"), state.detail.get("region"), out)
    if forced_batch:
        out.info("backend batch: an input waits for an unfinished Batch run")
    return Plan(entry=entry, run_id=run_id, backend=backend, state=state, preset=preset, values=values, inputs=bound,
                max_runtime_s=max_runtime_s, attempts=attempts, env=env, form=form, dependencies=dependencies,
                parents=parents, price=cost_view(entry, preset, max_runtime_s, attempts, quote), label=label,
                created_at=created, rerun_of=request.rerun_of, extra_env=extra, commit=commit, dirty=dirty)


def outputs_view(plan: Plan, settings) -> dict:
    bucket = outputs_bucket(plan.state, settings)
    prefix = f"{OUTPUTS_ROOT}{plan.entry.id}/{plan.run_id}/"
    return {"uri": f"s3://{bucket}/{prefix}" if bucket else None, "prefix": prefix,
            "expires_on": expires_on(plan.created_at, settings), "records_uri": records_uri(plan.state, settings)}


def make_record(plan: Plan, settings, client) -> dict:
    """The local run record (``pai.edh.run/v1``); the exact form is included, never a token."""
    commit, dirty = plan.commit, plan.dirty
    state = plan.state
    record = {
        "schema": RUN_SCHEMA, "run_id": plan.run_id, "label": plan.label, "entry": plan.entry.ref(),
        "preset": plan.preset, "settings": dict(plan.values),
        "inputs": {k: {"uri": v["uri"], "from_run": v["from_run"], "kind": v["kind"],
                       **({"default": v["default"]} if v.get("default") else {})} for k, v in plan.inputs.items()},
        "parents": list(plan.parents), "rerun_of": plan.rerun_of, "pipeline": None,
        "backend": {"kind": plan.backend, "queue": state.detail.get("queue"),
                    "definition_arn": state.detail.get("definition_arn"), "revision": state.detail.get("revision"),
                    "cluster": state.detail.get("cluster"), "namespace": state.detail.get("namespace")},
        "image": {"uri": state.detail.get("image"), "base_uri": None, "contract": state.detail.get("contract")},
        "request": dict(plan.form),
        "limits": {"max_runtime_s": plan.max_runtime_s, "attempts": plan.attempts},
        "owner": {"user": batch._user(settings, client), "verified": False, "source": "claimed"},
        "edh": {"cluster_id": getattr(settings, "cluster_id", None), "job_id": None,
                "k8s_job": plan.run_id if plan.backend == "eks" else None},
        "source": {"tool": "cli", "cli_version": __version__, "git_commit": commit, "dirty": dirty},
        "price": plan.price, "outputs": outputs_view(plan, settings), "created_at": iso(plan.created_at),
        "state": "planned", "dependencies": list(plan.dependencies),
    }
    return record


def plan_document(plan: Plan, settings, client) -> dict:
    state = plan.state
    return {
        "schema": PLAN_SCHEMA, "run_id": plan.run_id, "entry": plan.entry.ref(), "backend": plan.backend,
        "request": dict(plan.form),
        "definition_revision": ({"name": state.detail.get("definition"), "revision": state.detail.get("revision"),
                                 "arn": state.detail.get("definition_arn")} if plan.backend == "batch" else None),
        "eks": ({"cluster": state.detail.get("cluster"), "namespace": state.detail.get("namespace")}
                if plan.backend == "eks" else None),
        "image": {"uri": state.detail.get("image"), "contract": state.detail.get("contract")},
        "price": plan.price, "record": make_record(plan, settings, client), "created_at": iso(plan.created_at),
        "used_by": None,
    }


def summary_lines(plan: Plan, settings, states: Mapping | None = None) -> list:
    entry, state = plan.entry, plan.state
    others = ""
    if states is not None:
        rest = [f"{b}: {s.state}" for b, s in (states.get(entry.id) or {}).items()
                if b != plan.backend and s.state != NOT_DECLARED]
        others = f" · {', '.join(rest)}" if rest else ""
    if plan.backend == "batch":
        where = (f"batch · {state.detail.get('definition')}:{state.detail.get('revision')} on "
                 f"{state.detail.get('queue')} ({state.detail.get('instance_type') or 'instance type unknown'})")
    else:
        where = (f"eks · {state.detail.get('cluster')} namespace {state.detail.get('namespace')} "
                 f"({state.detail.get('instance_type') or 'instance type unknown'})")
    lines = [f"entry     {entry.id} v{entry.version} ({entry.maturity}) · preset {plan.preset}",
             f"backend   {where}{others}"]
    if state.state != "ready":
        lines.append(f"note      {state.state}: {state.reason}")
    lines.append(f"image     {short_image(state.detail.get('image'))} (run contract {state.detail.get('contract')})")
    shown = " ".join(f"{entry.settings[k]['env']}={v}" for k, v in plan.values.items())
    if shown:
        lines.append(f"settings  {shown}")
    for key, item in plan.inputs.items():
        origin = f" (run {item['from_run']})" if item.get("from_run") else ""
        value = item["uri"] or "the deployment's default (the EKS front door sets it)"
        lines.append(f"input     {setting_flag(key, entry.inputs[key])} {value}{origin}")
    if plan.dependencies:
        lines.append(f"after     {', '.join(plan.dependencies)}")
    lines.append(f"runtime   max {human_duration(plan.max_runtime_s)} (+ up to {human_duration(entry.startup_s)} "
                 "start-up)")
    price = plan.price
    if price.get("hourly"):
        parts = [f"${price['hourly']:.2f}/h"]
        if price.get("expected") is not None:
            parts.append(f"expected ~{money(price['expected'])} ({price.get('expected_source') or 'unknown'})")
        parts.append(f"at most ~{money(price['cap'])} ({price['attempts']} attempt"
                     f"{'s' if price['attempts'] != 1 else ''} × "
                     f"{human_duration(plan.max_runtime_s + price['startup_s'])})")
        if plan.backend == "eks":
            parts.append("node price only")
        lines.append("cost      " + " · ".join(parts))
    else:
        lines.append("cost      unknown")
    outputs = outputs_view(plan, settings)
    lines.append(f"outputs   {outputs['uri'] or outputs['prefix']} (kept until {outputs['expires_on']}; `pai edh runs "
                 "keep` copies them)")
    return lines


# =============================================================================================================
# Local records (<state dir>/runs/<run id>.json)
# =============================================================================================================

def runs_dir() -> Path:
    return state_dir() / "runs"


def record_path(run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id or ""):
        raise BatchFailure(EXIT_USAGE, f"{run_id!r} is not a run id")
    return runs_dir() / f"{run_id}.json"


def read_record(run_id: str) -> dict | None:
    try:
        data = _read_private(record_path(run_id))
    except BatchFailure:
        return None
    return data if isinstance(data, dict) and data.get("schema") == RUN_SCHEMA else None


def write_record(record: Mapping) -> None:
    _write_private(record_path(str(record["run_id"])), dict(record))


def local_records() -> list:
    folder = runs_dir()
    if not folder.is_dir() or not _owner_only_dir(folder):
        return []
    found = []
    for path in folder.glob("*.json"):
        data = _read_private(path)
        if isinstance(data, dict) and data.get("schema") == RUN_SCHEMA and RUN_ID_RE.match(str(data.get("run_id"))):
            found.append(data)
    return sorted(found, key=lambda r: str(r.get("created_at") or ""), reverse=True)


def _taken_run_ids():
    return lambda run_id: record_path(run_id).exists()


# =============================================================================================================
# Submit
# =============================================================================================================

def submit(ctx, out, settings, client, plan: Plan, record: dict) -> dict:
    """Write the local record, POST once, and return the result data (job id, next steps)."""
    record["state"] = "submitting"
    write_record(record)
    entry = plan.entry
    if plan.backend == "batch":
        job_id = batch.post_job(
            client, plan.form, out, queue=plan.form.get("job_queue"),
            lost_hint=(f"The run may still have been submitted. Check with `pai edh runs list --since 1h` (run "
                       f"{plan.run_id}) before submitting again."),
            refused_hint=("AWS Batch refused the job. Usual cause: the PAI submit policy is not attached to EDH's "
                          "controller role yet; whoever did the one-time setup attaches it once (step OP-I2, pai edh "
                          "admin bundle render). Check: pai edh doctor --aws."))
        record["edh"]["job_id"] = job_id
        verified = None
    else:
        reply = eks_backend().submit_job(client, settings, plan.form) or {}
        for warning in reply.get("warnings") or []:
            out.warn(str(warning))
        record["edh"]["k8s_job"] = reply.get("name") or plan.run_id
        record["edh"]["k8s_uid"] = reply.get("uid")
        job_id = None
        verified = reply.get("verified")
    record["state"] = "submitted"
    record["submitted_at"] = iso(_now())
    write_record(record)
    next_steps = [f"pai edh runs watch {plan.run_id}", f"pai edh runs show {plan.run_id}",
                  f"pai edh runs logs {plan.run_id} --follow"]
    return {"run_id": plan.run_id, "entry": entry.ref(), "backend": plan.backend, "job_id": job_id,
            "k8s_job": record["edh"].get("k8s_job"), "verified": verified,
            "definition": (f"{plan.state.detail.get('definition')}:{plan.state.detail.get('revision')}"
                           if plan.backend == "batch" else None),
            "queue": plan.state.detail.get("queue"), "cluster": plan.state.detail.get("cluster"),
            "preset": plan.preset, "settings": {entry.settings[k]["env"]: v for k, v in plan.values.items()},
            "inputs": record["inputs"], "max_runtime_seconds": plan.max_runtime_s, "price": plan.price,
            "outputs": record["outputs"], "next_steps": next_steps}


# =============================================================================================================
# Watch
# =============================================================================================================

@dataclass
class WatchTarget:
    run_id: str
    entry: Entry | None
    backend: str
    job_id: str | None = None
    name: str | None = None
    cluster: str | None = None
    namespace: str | None = None
    created: datetime | None = None
    records: str | None = None
    outputs_uri: str | None = None
    hourly: float | None = None
    startup_s: int = 0
    state: str | None = None
    since: float | None = None
    transitions: list = field(default_factory=list)
    misses: int = 0
    first_miss: float | None = None
    final: bool = False
    kind: str | None = None
    exit_code: Any = None
    reason: str | None = None
    result: str | None = None
    progress: str | None = None
    hinted: bool = False
    started_at: datetime | None = None
    stopped_at: datetime | None = None
    runtime_s: int | None = None
    cost: float | None = None
    job: dict | None = None


_KIND_STATE = {"timeout": "timed-out", "deadline": "timed-out", "cancelled": "cancelled", "lost": "lost"}
_STATE_KIND = {"timed-out": "timeout", "cancelled": "cancelled", "lost": "lost", "failed": "exit-code"}
_PHASES ={"SUBMITTED": "", "PENDING": "waiting for a dependency", "RUNNABLE": "waiting for capacity",
           "STARTING": "pulling the image", "RUNNING": "running", "SUCCEEDED": "", "FAILED": "",
           "Pending": "waiting for a GPU node", "Starting": "starting", "Running": "running"}
_SUCCESS = ("SUCCEEDED", "Succeeded")
_FAILURE = ("FAILED", "Failed")


def _clock() -> str:
    return _now().strftime("%H:%M:%S")


def _emit_event(out, target: WatchTarget | None, event_type: str, text: str | None, **fields) -> None:
    if out.as_json:
        event = {"type": event_type, "run_id": target.run_id if target else None, "time": iso(_now()), **fields}
        out.emit_line(event)
    elif text is not None:
        click.echo(batch._scrub(text), err=True)


def _prefix(target: WatchTarget, many: bool) -> str:
    return f"{target.run_id} " if many else ""


def _transition(out, target: WatchTarget, state: str, many: bool, job: Mapping | None = None) -> None:
    if state == target.state:
        return
    now = _monotonic()
    dwell = ""
    if target.state in ("RUNNABLE", "Pending") and target.since is not None:
        dwell = f"waited {human_duration(int(now - target.since))} for capacity"
    elif target.state in ("STARTING", "Starting") and target.since is not None:
        dwell = f"pulled in {human_duration(int(now - target.since))}"
    target.transitions.append({"state": state, "at": iso(_now()),
                               "after_s": int(now - target.since) if target.since is not None else None,
                               "previous": target.state})
    target.state, target.since = state, now
    phase = _PHASES.get(state, "")
    if state in _SUCCESS + _FAILURE:
        return
    line = f"{_clock()} {_prefix(target, many)}{state:<10} {phase:<28} {dwell}".rstrip()
    _emit_event(out, target, "status", line, state=state, phase=phase or None, dwell=dwell or None,
                backend=target.backend)


def _finish(out, target: WatchTarget, success: bool, many: bool, settings) -> None:
    target.final = True
    if success:
        target.kind = None
    elif target.kind is None:
        target.kind = "exit-code"
    runtime = None
    if target.started_at and target.stopped_at:
        runtime = max(0, int((target.stopped_at - target.started_at).total_seconds()))
    cost = None
    if target.hourly and runtime is not None:
        pull = next((t["after_s"] for t in target.transitions if t.get("previous") in ("STARTING", "Starting")
                     and t.get("after_s") is not None), None)
        cost = round((runtime + (pull if pull is not None else target.startup_s)) / 3600 * target.hourly, 2)
    state = "SUCCEEDED" if success else "FAILED"
    detail = f"exit {target.exit_code}" if target.exit_code is not None else ""
    if not success and target.reason:
        detail = f"{detail} {target.reason}".strip()
    tail = " · ".join(x for x in (f"ran {human_duration(runtime)}" if runtime is not None else "",
                                  f"~{money(cost)}" if cost is not None else "") if x)
    line = f"{_clock()} {_prefix(target, many)}{state:<10} {detail[:60]:<28} {tail}".rstrip()
    target.runtime_s, target.cost = runtime, cost
    _emit_event(out, target, "status", line, state=_view_state(target), kind=target.kind,
                exit_code=target.exit_code, reason=target.reason, runtime_s=runtime, cost=cost)


def _view_state(target: WatchTarget) -> str:
    if target.final:
        return _KIND_STATE.get(target.kind, "failed") if target.kind else "succeeded"
    return (target.state or "unknown").lower()


def _final_view(target: WatchTarget, settings) -> dict:
    view = {"run_id": target.run_id, "entry": target.entry.id if target.entry else None, "backend": target.backend,
            "job_id": target.job_id, "k8s_job": target.name, "state": _view_state(target), "final": target.final,
            "kind": target.kind, "exit_code": target.exit_code, "reason": target.reason, "result": target.result,
            "phases": target.transitions,
            "outputs": {"uri": target.outputs_uri, "expires_on": expires_on(target.created, settings),
                        "partial": f"{target.outputs_uri}partial/" if target.kind and target.outputs_uri else None},
            "runtime_s": target.runtime_s, "cost": target.cost}
    if target.entry and target.final and not target.kind:
        view["next"] = next_commands(target.entry, target.run_id, _record_settings(target.run_id))
    return view


def _record_settings(run_id: str) -> dict:
    return dict((read_record(run_id) or {}).get("settings") or {})


def next_commands(entry: Entry, run_id: str, values: Mapping) -> list:
    """The entry's ``next`` hooks whose conditions hold for this run's settings."""
    commands = []
    for hook in entry.next_hooks:
        conditions = hook.get("when") or {}
        ok = True
        for key, wanted in conditions.items():
            spec = entry.settings.get(key) or {}
            try:
                if values.get(key) != render_value(spec, wanted, key):
                    ok = False
            except BatchFailure:
                ok = False
        if ok and hook.get("entry") and hook.get("input"):
            flag = "--" + str(hook["input"]).replace("_", "-")
            commands.append(f"pai edh run {hook['entry']} {flag} {run_id} --watch")
    return commands


def _batch_update(out, target: WatchTarget, job: Mapping, many: bool, settings) -> None:
    status = str(job.get("status") or "")
    target.job = dict(job)
    target.started_at = parse_iso(job.get("startedAt")) or target.started_at
    target.stopped_at = parse_iso(job.get("stoppedAt")) or target.stopped_at
    if status in _SUCCESS:
        _transition(out, target, status, many, job)
        target.exit_code = ((job.get("container") or {}).get("exitCode"))
        _finish(out, target, True, many, settings)
    elif status in _FAILURE:
        _transition(out, target, status, many, job)
        target.kind = batch.failure_kind(dict(job))
        attempts = [a for a in job.get("attempts") or [] if isinstance(a, Mapping)]
        container = (attempts[-1].get("container") if attempts else None) or job.get("container") or {}
        target.exit_code = container.get("exitCode")
        target.reason = batch._scrub(job.get("statusReason") or container.get("reason") or "") or None
        _finish(out, target, False, many, settings)
    elif status:
        _transition(out, target, status, many, job)


def _eks_update(out, target: WatchTarget, job: Mapping, many: bool, settings) -> None:
    state = str(job.get("state") or "")
    target.started_at = parse_iso(job.get("started_at")) or target.started_at
    target.stopped_at = parse_iso(job.get("completed_at")) or target.stopped_at
    if state in _SUCCESS:
        _transition(out, target, state, many)
        target.exit_code = job.get("exit_code", 0)
        _finish(out, target, True, many, settings)
    elif state in _FAILURE:
        _transition(out, target, state, many)
        reason = str(job.get("reason") or "")
        target.kind = "deadline" if "DeadlineExceeded" in reason else (job.get("kind") or "exit-code")
        target.reason = batch._scrub(reason) or None
        target.exit_code = job.get("exit_code")
        _finish(out, target, False, many, settings)
    elif state:
        _transition(out, target, state, many)


class RecordsReader:
    """Run records written by the run contract (``s3://<records>/v1/...``), read with the caller's own credentials.

    Every failure (no credentials, access denied, no object) reads as "not available"; ``denied`` tells why."""

    def __init__(self, settings, uri: str | None, region: str | None = None):
        self.uri = uri
        self.denied = False
        self._client = None
        self._tried = False
        self.settings, self.region = settings, region
        parts = split_s3(f"{uri}/") if uri else None
        self.bucket = parts[0] if parts else None
        self.root = (parts[1].rstrip("/") + "/") if parts and parts[1].strip("/") else ""

    def client(self):
        if not self._tried:
            self._tried = True
            session = aws_session(self.settings, self.region) if self.bucket else None
            self._client = session.client("s3", region_name=self.region) if session is not None else None
        return self._client

    def get_json(self, key: str) -> dict | None:
        data = self.get_bytes(key, 1024 * 1024)
        try:
            parsed = json.loads(data) if data is not None else None
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def get_bytes(self, key: str, limit: int) -> bytes | None:
        s3 = self.client()
        if s3 is None:
            return None
        try:
            reply = s3.get_object(Bucket=self.bucket, Key=f"{self.root}{key}")
            return reply["Body"].read(limit)
        except Exception as exc:  # noqa: BLE001 - records are optional
            if _aws_code(exc) in ("AccessDenied", "AccessDeniedException", "403"):
                self.denied = True
            return None

    def list(self, prefix: str, limit: int = 1000) -> list:
        s3 = self.client()
        if s3 is None:
            return []
        return list_objects(s3, self.bucket, f"{self.root}{prefix}", limit, self)


def _aws_code(exc: Exception) -> str:
    try:
        return str(exc.response["Error"]["Code"])  # botocore ClientError
    except (AttributeError, KeyError, TypeError):
        return ""


def list_objects(s3, bucket: str, prefix: str, limit: int = 1000, reader=None) -> list:
    """``[{"key", "size", "last_modified"}]`` under a prefix (at most ``limit``); [] when the read is refused."""
    found, token = [], None
    try:
        while len(found) < limit:
            kwargs = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": min(1000, limit - len(found))}
            if token:
                kwargs["ContinuationToken"] = token
            reply = s3.list_objects_v2(**kwargs)
            for item in reply.get("Contents") or []:
                found.append({"key": item.get("Key"), "size": item.get("Size"),
                              "last_modified": iso(parse_iso(item.get("LastModified")))})
            token = reply.get("NextContinuationToken")
            if not reply.get("IsTruncated") or not token:
                break
    except Exception as exc:  # noqa: BLE001
        if reader is not None and _aws_code(exc) in ("AccessDenied", "AccessDeniedException", "403"):
            reader.denied = True
        return []
    return found


def _records_update(out, target: WatchTarget, reader: RecordsReader, many: bool, settings=None, *,
                    final: bool = False) -> None:
    """Progress (``heartbeat.json``) and the result line (``status.json``) from the run records.

    EDH's listing decides how a Batch run ended (a status from an earlier attempt must not mark a retried run as
    failed). For EKS, whose listing hides failures behind an empty answer, a final ``status.json`` ends the watch.
    """
    if target.entry is None or not reader.bucket:
        return
    base = f"runs/{target.entry.id}/{target.run_id}/"
    beat = None if final else reader.get_json(base + "heartbeat.json")
    progress = (beat or {}).get("progress")
    if isinstance(progress, Mapping) and progress.get("current") is not None:
        current, total = progress.get("current"), progress.get("total")
        try:
            percent = f" ({int(int(current) * 100 / int(total))}%)" if total else ""
        except (TypeError, ValueError, ZeroDivisionError):
            percent = ""
        unit = (target.entry.outputs.get("progress") or {}).get("unit") or "step"
        text = f"{unit} {current}/{total}{percent}" if total else f"{unit} {current}"
        if text != target.progress:
            target.progress = text
            _emit_event(out, target, "progress", f"{_clock()} {_prefix(target, many)}{'':<10} {text}",
                        current=current, total=total)
    status = reader.get_json(base + "status.json")
    if isinstance(status, Mapping):
        if status.get("result"):
            target.result = batch._scrub(str(status["result"]))[:300]
        state = str(status.get("state") or "")
        if target.backend == "eks" and not target.final and state in ("succeeded",) + TERMINAL_FAILED:
            target.kind = None if state == "succeeded" else str(status.get("kind") or _STATE_KIND.get(state, "exit-code"))
            target.exit_code = status.get("exit_code")
            target.stopped_at = parse_iso((status.get("timings") or {}).get("ended_at")) or target.stopped_at
            target.started_at = parse_iso((status.get("timings") or {}).get("started_at")) or target.started_at
            _finish(out, target, state == "succeeded", many, settings)


def watch_runs(ctx, out, settings, client, targets: list, timeout_s: int | None = None) -> dict:
    """Follow runs to their end. Returns the final data; raises BatchFailure 10 (a run failed), 6 (watch timeout)
    or 130 (Ctrl-C: nothing is cancelled)."""
    many = len(targets) > 1
    readers = {}
    for target in targets:
        if target.records and target.records not in readers:
            readers[target.records] = RecordsReader(settings, target.records, getattr(settings, "region", None))
    start = _monotonic()
    last_list = last_records = None
    module = eks_backend() if any(t.backend == "eks" for t in targets) else None
    if module is None and any(t.backend == "eks" for t in targets):
        raise BatchFailure(EXIT_NOT_FOUND, "this pai CLI has no EKS front-door support installed, so it cannot follow "
                                           "EKS runs", hint="See the run with: pai edh runs show RUN")
    unknown = [t.run_id for t in targets if t.backend not in BACKENDS]
    if unknown:
        raise BatchFailure(EXIT_USAGE, f"only Batch and EKS runs can be watched ({', '.join(unknown)}); a local run "
                                       "is followed by the terminal that started it")
    try:
        while True:
            now = _monotonic()
            if last_list is None or now - last_list >= LIST_SECONDS:
                last_list = now
                open_batch = [t for t in targets if t.backend == "batch" and not t.final]
                if open_batch:
                    oldest = min((t.created for t in open_batch if t.created), default=_now())
                    hours = int(math.ceil(max(0.0, (_now() - oldest).total_seconds()) / 3600)) + 1
                    jobs = {j.get("jobId"): j for j in batch.own_jobs(client, hours * 3600)}
                    for target in open_batch:
                        job = jobs.get(target.job_id)
                        if job is None:
                            target.misses += 1
                            target.first_miss = target.first_miss if target.first_miss is not None else now
                            if target.misses >= LOST_LISTINGS and now - target.first_miss >= LOST_SECONDS:
                                reader = readers.get(target.records)
                                status = reader.get_json(f"runs/{target.entry.id}/{target.run_id}/status.json") if (
                                    reader is not None and target.entry is not None) else None
                                if status is None:
                                    target.kind = "lost"
                                    target.reason = "the job vanished from EDH's listing and has no readable status"
                                    _finish(out, target, False, many, settings)
                                elif str(status.get("state")) in ("succeeded",) + TERMINAL_FAILED:
                                    target.kind = None if status.get("state") == "succeeded" else str(
                                        status.get("kind") or "exit-code")
                                    target.exit_code = status.get("exit_code")
                                    _finish(out, target, status.get("state") == "succeeded", many, settings)
                        else:
                            target.misses, target.first_miss = 0, None
                            _batch_update(out, target, job, many, settings)
                open_eks = [t for t in targets if t.backend == "eks" and not t.final]
                if open_eks and module is not None:
                    for namespace in sorted({t.namespace for t in open_eks}, key=str):
                        listed = {j.get("name"): j for j in module.list_jobs(client, settings, namespace=namespace)
                                  or [] if isinstance(j, Mapping)}
                        for target in (t for t in open_eks if t.namespace == namespace):
                            if target.name in listed:  # an empty listing means "unknown", never "lost"
                                _eks_update(out, target, listed[target.name], many, settings)
            if readers and (last_records is None or now - last_records >= RECORDS_SECONDS):
                last_records = now
                for target in targets:
                    if target.records in readers and not target.final and (
                            target.backend == "eks" or target.state not in (None, "SUBMITTED")):
                        _records_update(out, target, readers[target.records], many, settings)
            for target in targets:
                if not target.final and not target.hinted and target.since is not None and \
                        now - target.since >= HINT_SECONDS:
                    if target.state == "RUNNABLE":
                        target.hinted = True
                        _emit_event(out, target, "hint", f"hint     {_prefix(target, many)}still waiting for capacity "
                                    "after 10 minutes: the compute environment is at its max vCPUs, or the Region has "
                                    "no capacity for its instance type", hint="capacity")
                    elif target.state == "Pending":
                        target.hinted = True
                        _emit_event(out, target, "hint", f"hint     {_prefix(target, many)}pending for 10 minutes: "
                                    "capacity, the autoscaler, or the GPU quota", hint="capacity")
            if all(t.final for t in targets):
                break
            if timeout_s is not None and now - start >= timeout_s:
                data = {"runs": [_final_view(t, settings) for t in targets]}
                raise BatchFailure(EXIT_TIMEOUT, f"stopped watching after {human_duration(timeout_s)}; the run "
                                                 "continues",
                                   hint=f"Re-attach: pai edh runs watch {' '.join(t.run_id for t in targets)}",
                                   kind="watch-timeout", data=data)
            _sleep(TICK_SECONDS)
    except KeyboardInterrupt:
        data = {"runs": [_final_view(t, settings) for t in targets]}
        raise BatchFailure(EXIT_INTERRUPTED, "interrupted; nothing was cancelled and the run continues",
                           hint=f"Re-attach: pai edh runs watch {' '.join(t.run_id for t in targets)}",
                           kind="interrupted", data=data) from None
    for target in targets:
        if target.records in readers and target.result is None:
            _records_update(out, target, readers[target.records], many, settings, final=True)
    views = [_final_view(t, settings) for t in targets]
    for target, view in zip(targets, views):
        _update_local_state(target, view)
        if out.as_json:
            continue
        if view.get("result"):
            click.echo(f"result   {_prefix(target, many)}{view['result']}", err=True)
        if view["outputs"]["uri"]:
            where = view["outputs"]["uri"] if not target.kind else view["outputs"]["uri"] + "partial/"
            label = "outputs " if not target.kind else "partial "
            click.echo(f"{label} {_prefix(target, many)}{where}  (expires {view['outputs']['expires_on']})", err=True)
        for command in view.get("next") or []:
            click.echo(f"next     {command}", err=True)
    data = {"runs": views} if many else views[0]
    failed = [t for t in targets if t.kind]
    if failed:
        first = failed[0]
        message = f"run {first.run_id} failed ({first.kind})"
        if first.kind == "run-id-conflict":
            message = f"run id {first.run_id} is already used by another job; nothing ran. Submit again without --name."
        raise BatchFailure(EXIT_RUN_FAILED, message, kind=first.kind, data=data,
                           hint=f"Details: pai edh runs show {first.run_id} · logs: pai edh runs logs {first.run_id}")
    return data


def _update_local_state(target: WatchTarget, view: Mapping) -> None:
    record = read_record(target.run_id)
    if record is None:
        return
    record["state"] = view.get("state")
    if view.get("kind"):
        record["kind"] = view["kind"]
    try:
        write_record(record)
    except OSError:
        pass


def target_from_plan(plan: Plan, settings, result: Mapping) -> WatchTarget:
    outputs = outputs_view(plan, settings)
    return WatchTarget(run_id=plan.run_id, entry=plan.entry, backend=plan.backend, job_id=result.get("job_id"),
                       name=result.get("k8s_job"), cluster=plan.state.detail.get("cluster"),
                       namespace=plan.state.detail.get("namespace"), created=plan.created_at,
                       records=outputs["records_uri"] if plan.state.detail.get("contract") == "v1" else None,
                       outputs_uri=outputs["uri"], hourly=plan.price.get("hourly"), startup_s=plan.entry.startup_s,
                       state="SUBMITTED" if plan.backend == "batch" else None, since=_monotonic())


# =============================================================================================================
# The `run` command tree
# =============================================================================================================

class _Opt(click.Option):
    def __init__(self, *args, section: str = "Run options", **kwargs):
        super().__init__(*args, **kwargs)
        self.section = section


def _preset_note(entry: Entry, key: str) -> str:
    parts = []
    for name, preset in entry.presets.items():
        value = (preset.get("settings") or {}).get(key)
        if value is not None:
            parts.append(f"{name} {str(value).lower() if isinstance(value, bool) else value}")
    return ", ".join(parts)


def _setting_help(entry: Entry, key: str, spec: Mapping) -> str:
    text = entry.setting_help(key)
    notes = []
    presets = _preset_note(entry, key)
    if presets:
        notes.append(presets)
    elif "default" in spec and spec["default"] is not None:
        default = spec["default"]
        notes.append(f"default: {str(default).lower() if isinstance(default, bool) else default}")
    if spec.get("type") == "number" and (spec.get("min") is not None or spec.get("max") is not None):
        notes.append(f"{spec.get('min', '')}<=x<={spec.get('max', '')}")  # integers: Click shows the range
    if spec.get("required"):
        notes.append("required")
    if spec.get("unit"):
        notes.append(str(spec["unit"]))
    return f"{text}  [{'; '.join(notes)}]" if notes else text


def _entry_params(entry: Entry) -> list:
    params = []
    for key, spec in entry.settings.items():
        flag = setting_flag(key, spec)
        section = "Advanced settings" if spec.get("advanced") else "Settings"
        kind = spec.get("type")
        help_text = _setting_help(entry, key, spec)
        if kind == "boolean":
            params.append(_Opt([f"{flag}/--no-{flag[2:]}", f"s__{key}"], default=None, help=help_text,
                               section=section))
            continue
        if kind == "integer":
            lo, hi = spec.get("min"), spec.get("max")
            ptype = click.IntRange(lo if isinstance(lo, int) else None, hi if isinstance(hi, int) else None)
        elif kind == "enum":
            ptype = click.Choice([str(c) for c in spec.get("choices") or []])
        else:
            ptype = click.STRING
        metavar = {"duration": "DURATION", "s3-uri": "S3_URI", "s3-prefix": "S3_PREFIX", "sha256": "SHA256",
                   "number": "NUMBER"}.get(kind)
        params.append(_Opt([flag, f"s__{key}"], type=ptype, default=None, help=help_text, section=section,
                           metavar=metavar))
    for key, spec in entry.inputs.items():
        kinds = "/".join(spec.get("kinds") or [])
        what = f"a run of a {kinds} producer, or " if kinds else ""
        text = entry.input_help(key) or f"{what}an S3 URI"
        notes = "required" if spec.get("required") and spec.get("default") is None else ""
        params.append(_Opt([setting_flag(key, spec), f"i__{key}"], default=None, metavar="S3_URI|RUN",
                           help=f"{text}  [{notes}]" if notes else text, section="Inputs"))
    presets = list(entry.presets)
    cap = human_duration(entry.cap_s)
    local = local_module() if isinstance(entry.backends.get("local"), Mapping) else None
    run_options = [
        _Opt(["--preset"], type=click.Choice(presets) if presets else click.STRING, default=None,
             help=f"Starting values; setting flags win  [default: {entry.default_preset}]"),
        _Opt(["--set", "sets"], multiple=True, metavar="KEY=VALUE",
             help="Any setting or input by catalog key (repeatable; for scripts and pipelines)."),
        _Opt(["--backend"], type=click.Choice(["auto", *BACKENDS, *(["local"] if local else [])]), default="auto",
             show_default=True, help=f"auto = the first ready of: {', '.join(entry.preferred) or 'none'}."),
        _Opt(["--cluster"], metavar="NAME", help="EKS cluster (when several offer this entry)."),
        _Opt(["--max-runtime"], metavar="DURATION",
             help=f"Stop after this long; outputs are uploaded first  [presets: "
                  f"{', '.join(f'{p} {human_duration(entry.preset_runtime_s(p))}' for p in presets)}; limit {cap}]"),
        _Opt(["--allow-long"], is_flag=True, help=f"Allow --max-runtime above the preset's (never above {cap})."),
        _Opt(["--after"], multiple=True, metavar="RUN", help="Start only after RUN succeeds (repeatable; Batch only)."),
        _Opt(["--name"], metavar="RUN_ID", help=f"Own run id  [default: {entry.id}-<yymmdd>-<hhmmss>-<4 hex>]"),
        _Opt(["--label"], metavar="TEXT", help="Short label stored in the record (at most 40 characters; never "
                                               "confidential)."),
        _Opt(["--dry-run"], is_flag=True, help="Resolve read-only and print the exact request; submit nothing."),
        _Opt(["--plan-out"], metavar="FILE", type=click.Path(dir_okay=False),
             help="With --dry-run: save the request for `pai edh run --from-plan`."),
        _Opt(["--watch"], is_flag=True, help="Follow the run to its end; the exit code is the outcome."),
        _Opt(["--watch-timeout"], metavar="DURATION", help="Stop watching after this long (exit 6; the run continues)."),
        _Opt(["--require-current"], is_flag=True,
             help="Refuse when the deployed entry differs from this checkout (exit 8)."),
        _Opt(["--yes"], is_flag=True, help="Do not ask for confirmation."),
        _Opt(["--json", "as_json"], is_flag=True, help="pai.edh/v1 JSON (JSON Lines with --watch)."),
    ]
    if entry.allows_unlisted_env:
        run_options.append(_Opt(["--env", "env_pairs"], multiple=True, metavar="NAME=VALUE",
                                help="Another environment variable (never a secret; visible in EDH's logs)."))
    if entry.allows_command_override:
        run_options.append(_Opt(["--command"], metavar="TEXT", help="Replace the command (split like a shell command)."))
    if local is not None:
        run_options.insert(3, _Opt(["--local"], is_flag=True,
                                   help="Same as --backend local: the same image on this machine's GPU."))
        holder = local.local_options(lambda **kwargs: None)
        for param in reversed(getattr(holder, "__click_params__", [])):
            param.section = "Local options (with --local)"
            run_options.append(param)
    return params + run_options


def local_module():
    """``pai.edh.local_run`` (``pai edh run ENTRY --local``) when it is installed and usable, else None."""
    try:
        from pai.edh import local_run as module  # lazy: owned by the local-runs feature
    except Exception:  # noqa: BLE001 - a broken optional module must not break `pai edh run`
        return None
    names = ("run_entry_locally", "local_options", "options_from")
    return module if all(callable(getattr(module, name, None)) for name in names) else None


class EntryCommand(click.Command):
    """One catalog entry as a command, with sectioned help and JSON-aware usage errors."""

    def __init__(self, entry: Entry, catalog: Catalog):
        self.entry, self.catalog = entry, catalog

        @click.pass_context
        def callback(ctx, **kwargs):
            run_entry_command(ctx, entry.id, kwargs)

        super().__init__(entry.id, params=_entry_params(entry), callback=callback, help=entry.summary,
                         short_help=entry.title)

    def parse_args(self, ctx, args):
        given = list(args)  # click's parser consumes the list it is handed
        try:
            return super().parse_args(ctx, args)
        except click.UsageError as exc:
            if "--json" in given or _obj(ctx).get("json") or (_obj(ctx).get("run_defaults") or {}).get("json"):
                out = batch._Out(f"run.{self.entry.id}", True)
                out.fail(BatchFailure(EXIT_USAGE, exc.format_message()))
                ctx.exit(EXIT_USAGE)
            raise

    def format_help(self, ctx, formatter):
        entry = self.entry
        self.format_usage(ctx, formatter)
        formatter.write_paragraph()
        with formatter.indentation():
            formatter.write_text(f"{entry.title} · catalog v{entry.version} ({entry.maturity})")
            if entry.summary:
                formatter.write_text(entry.summary)
            produced = []
            for kind in entry.produced_kinds:
                consumers = sorted({e.id for e, _ in self.catalog.consumers_of(kind)})
                produced.append(f"{kind}" + (f" -> {', '.join(consumers)}" if consumers else ""))
            line = (f"Produces {'; '.join(produced)}." if produced else "") + (
                f" Docs: {entry.docs_path}" if entry.docs_path else "")
            if line.strip():
                formatter.write_text(line.strip())
        rows = []
        for name, preset in entry.presets.items():
            values = ", ".join(f"{k} {v}" for k, v in (preset.get("settings") or {}).items())
            expected = preset.get("expected") or {}
            expect = (f" · expected ~{expected['duration']} ({expected.get('source', 'unknown')})"
                      if expected.get("duration") else "")
            tag = " (default)" if name == entry.default_preset else ""
            rows.append((f"{name}{tag}", f"{values + ' · ' if values else ''}max "
                                         f"{human_duration(entry.preset_runtime_s(name))}{expect}"))
        if rows:
            with formatter.section("Presets"):
                formatter.write_dl(rows)
        sections: dict = {}
        for param in self.get_params(ctx):
            record = param.get_help_record(ctx)
            if record is None:
                continue
            sections.setdefault(getattr(param, "section", "Run options"), []).append(record)
        order = ["Settings", "Advanced settings", "Inputs", "Run options"]
        for name in order + [s for s in sections if s not in order]:
            if sections.get(name):
                with formatter.section(name):
                    formatter.write_dl(sections[name])
        formatter.write_paragraph()
        formatter.write_text(f"Outputs: s3://<checkpoints-bucket>/{OUTPUTS_ROOT}{entry.id}/<run id>/ (kept "
                             f"{DEFAULT_OUTPUTS_EXPIRE_DAYS} days; `pai edh runs keep` copies them)")
        formatter.write_text("Exit codes: 0 submitted (with --watch: succeeded) · 2 usage · 3 auth · 4 not ready · 5 EDH "
                             "error · 6 watch timeout · 7 transport · 8 conflict · 10 run failed · 130 interrupted (the "
                             "run continues)")


def _settings_for(ctx):
    obj = _obj(ctx)
    settings = obj.get("settings")
    if settings is None:
        try:
            from pai.edh.config import load_settings

            settings = load_settings(cluster_id=obj.get("cluster_id"))
        except Exception:  # noqa: BLE001 - help and command lookup must not fail on settings
            settings = None
    return settings


def _catalog_or_none(ctx) -> Catalog | None:
    obj = _obj(ctx)
    if "catalog_error" in obj:
        return None
    try:
        return load_catalog(obj, _settings_for(ctx))
    except BatchFailure as failure:
        obj["catalog_error"] = failure
        return None


class RunGroup(click.Group):
    """``pai edh run``: one generated command per catalog entry (built from the lock when looked up)."""

    def list_commands(self, ctx):
        catalog = _catalog_or_none(ctx)
        return sorted(catalog.entries) if catalog else []

    def get_command(self, ctx, name):
        catalog = _catalog_or_none(ctx)
        entry = catalog.entries.get(name) if catalog else None
        return EntryCommand(entry, catalog) if entry is not None else None

    def resolve_command(self, ctx, args):
        name = args[0] if args else ""
        command = self.get_command(ctx, name)
        if command is not None:
            return name, command, args[1:]
        obj = _obj(ctx)
        failure = obj.get("catalog_error")
        catalog = obj.get("job_catalog")
        if failure is None:
            failure = BatchFailure(EXIT_USAGE, unknown_entry_message(name, catalog) if isinstance(catalog, Catalog)
                                   else f"unknown catalog entry {name!r}")
        if ctx.params.get("as_json") or obj.get("json"):
            batch._Out("run", True).fail(failure)
            ctx.exit(failure.exit_code)
        raise click.UsageError(batch._scrub(failure.message) + (f"\n{failure.hint}" if failure.hint else ""), ctx)

    def format_commands(self, ctx, formatter):
        catalog = _catalog_or_none(ctx)
        if catalog is None:
            failure = _obj(ctx).get("catalog_error")
            with formatter.section("Entries"):
                formatter.write_text(failure.message if failure else "no job catalog")
            return
        settings = _settings_for(ctx)
        cached = read_cache(settings, catalog) if settings is not None else None
        rows = []
        for entry in sorted(catalog.entries.values(), key=lambda e: e.id):
            ready = ""
            if cached:
                states = cached["states"].get(entry.id) or {}
                ready = ", ".join(b for b in entry.preferred if b in states and states[b].ready) or "not ready"
            rows.append((entry.id, f"{entry.title}  {ready}".rstrip()))
        when = (datetime.fromtimestamp(float(cached["time"]), tz=timezone.utc).strftime("%H:%M UTC")
                if cached else None)
        title = (f"Entries (ready on this cluster at {when}; refresh: pai edh catalog)" if when else
                 "Entries (run `pai edh catalog` for readiness)")
        with formatter.section(title):
            formatter.write_dl(rows)
        with formatter.section("Examples"):
            first = "gpu-check" if "gpu-check" in catalog.entries else (sorted(catalog.entries) or ["ENTRY"])[0]
            for line in (f"pai edh run {first} --watch", f"pai edh run {first} --dry-run --json --plan-out plan.json",
                         "pai edh run --from-plan plan.json --yes"):
                formatter.write_text(line)


@click.group("run", cls=RunGroup, invoke_without_command=True, subcommand_metavar="ENTRY [SETTINGS]...")
@click.option("--from-plan", "plan_file", type=click.Path(dir_okay=False), metavar="FILE",
              help="Submit exactly the request saved by `--dry-run --plan-out FILE`.")
@click.option("--again", is_flag=True, help="With --from-plan: submit a used plan once more, with a new run id.")
@click.option("--watch", is_flag=True, help="Follow the run to its end; the exit code is the outcome.")
@click.option("--watch-timeout", metavar="DURATION", help="Stop watching after this long (exit 6).")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def run_group(ctx, plan_file, again, watch, watch_timeout, yes, as_json):
    """Run a catalog entry through EDH (AWS Batch or EKS).

    The entry's own default preset (usually its smoke preset) is used unless you pick another. List the
    entries, where they can run and what they cost with `pai edh catalog`; `pai edh run ENTRY --help` shows an
    entry's settings and presets.
    """
    obj = ctx.ensure_object(dict)
    if ctx.invoked_subcommand:
        obj["run_defaults"] = {"watch": watch, "watch_timeout": watch_timeout, "yes": yes, "json": as_json}
        return
    if plan_file:
        return run_from_plan(ctx, plan_file, again, watch, watch_timeout, yes, as_json)

    def body(out, settings, client):
        catalog = load_catalog(_obj(ctx), settings)
        states = discover(ctx, settings, client, catalog, out, fresh=False)
        ready = [{"id": e.id, "title": e.title,
                  "backends": [b for b in e.preferred if (states.get(e.id) or {}).get(b) and states[e.id][b].ready]}
                 for e in sorted(catalog.entries.values(), key=lambda e: e.id)]
        ready = [r for r in ready if r["backends"]]
        if not out.as_json:
            batch._table([{"id": r["id"], "title": r["title"], "backends": ", ".join(r["backends"])} for r in ready],
                         [("id", "ENTRY"), ("title", "TITLE"), ("backends", "READY ON")])
        raise BatchFailure(EXIT_USAGE, "name a catalog entry: pai edh run ENTRY (the ready ones are listed above; "
                                       "all of them: pai edh catalog)", data={"ready": ready})

    batch._run(ctx, "run", as_json, body)


def _request_from(entry: Entry, kwargs: Mapping) -> RunRequest:
    flags = {k[3:]: v for k, v in kwargs.items() if k.startswith("s__")}
    inputs = {k[3:]: v for k, v in kwargs.items() if k.startswith("i__")}
    return RunRequest(preset=kwargs.get("preset"), sets=tuple(kwargs.get("sets") or ()), flags=flags, inputs=inputs,
                      backend=kwargs.get("backend") or "auto", cluster=kwargs.get("cluster"),
                      max_runtime=kwargs.get("max_runtime"), allow_long=bool(kwargs.get("allow_long")),
                      after=tuple(kwargs.get("after") or ()), name=kwargs.get("name"), label=kwargs.get("label"),
                      env_pairs=tuple(kwargs.get("env_pairs") or ()), command=kwargs.get("command"),
                      require_current=bool(kwargs.get("require_current")), dry_run=bool(kwargs.get("dry_run")))


def _interactive(out) -> bool:
    return not out.as_json and batch._interactive()


def run_entry_command(ctx, entry_id: str, kwargs: Mapping) -> None:
    obj = _obj(ctx)
    defaults = obj.get("run_defaults") or {}
    as_json = bool(kwargs.get("as_json") or defaults.get("json"))
    watch = bool(kwargs.get("watch") or defaults.get("watch"))
    watch_timeout = kwargs.get("watch_timeout") or defaults.get("watch_timeout")
    yes = bool(kwargs.get("yes") or defaults.get("yes"))
    dry_run, plan_out = bool(kwargs.get("dry_run")), kwargs.get("plan_out")
    if kwargs.get("local") or kwargs.get("backend") == "local":
        return run_locally(ctx, entry_id, kwargs, as_json=as_json, yes=yes, dry_run=dry_run)

    def body(out, settings, client):
        if plan_out and not dry_run:
            raise BatchFailure(EXIT_USAGE, "--plan-out needs --dry-run (then submit it with pai edh run --from-plan)")
        timeout_s = duration_s(watch_timeout, "--watch-timeout", "s") if watch_timeout else None
        catalog = load_catalog(obj, settings)
        entry = catalog.entry(entry_id)
        request = _request_from(entry, kwargs)
        plan = plan_run(ctx, out, settings, client, catalog, entry, request, interactive=_interactive(out))
        return execute_plan(ctx, out, settings, client, plan, dry_run=dry_run, plan_out=plan_out, yes=yes,
                            watch=watch, timeout_s=timeout_s)

    batch._run(ctx, f"run.{entry_id}", as_json, body)


def run_locally(ctx, entry_id: str, kwargs: Mapping, *, as_json: bool, yes: bool, dry_run: bool) -> None:
    """``--local`` / ``--backend local``: hand the request to ``pai.edh.local_run`` (same values, same records)."""
    module = local_module()
    problem = None
    if module is None:
        problem = "local runs are not available in this pai installation"
    elif kwargs.get("local") and kwargs.get("backend") not in (None, "auto", "local"):
        problem = f"--local and --backend {kwargs.get('backend')} contradict each other"
    elif kwargs.get("plan_out"):
        problem = "--plan-out is for cloud runs; a local dry run prints the exact container command"
    if problem:
        def body(out, settings, client):
            raise BatchFailure(EXIT_USAGE, problem)

        return batch._run(ctx, f"run.{entry_id}", as_json, body)
    options = module.options_from(gpus=kwargs.get("gpus"), mount_source=kwargs.get("mount_source"),
                                  aws_profile=kwargs.get("aws_profile"), out_dir=kwargs.get("out_dir"),
                                  runtime_choice=kwargs.get("runtime_choice"),
                                  limit_resources=kwargs.get("limit_resources"),
                                  env_names=tuple(kwargs.get("pass_env") or ()))
    module.run_entry_locally(
        ctx, entry_id, preset=kwargs.get("preset"), flag_values={k[3:]: v for k, v in kwargs.items()
                                                                 if k.startswith("s__") and v is not None},
        set_pairs=tuple(kwargs.get("sets") or ()), inputs={k[3:]: v for k, v in kwargs.items()
                                                           if k.startswith("i__") and v is not None},
        max_runtime=kwargs.get("max_runtime"), allow_long=bool(kwargs.get("allow_long")), name=kwargs.get("name"),
        label=kwargs.get("label"), options=options, dry_run=dry_run, yes=yes, as_json=as_json,
        after=tuple(kwargs.get("after") or ()), command=f"run.{entry_id}")


def execute_plan(ctx, out, settings, client, plan: Plan, *, dry_run: bool, plan_out: str | None, yes: bool,
                 watch: bool, timeout_s: int | None, states: Mapping | None = None):
    """Show, confirm, submit and optionally follow a planned run; returns ``(data, human)`` for ``_run``."""
    for line in summary_lines(plan, settings, states):
        out.info(line)
    if dry_run:
        document = plan_document(plan, settings, client)
        if plan_out:
            _write_plan(Path(plan_out), document)
            out.info(f"plan      saved to {plan_out}; submit it with: pai edh run --from-plan {plan_out}")

        def human(d):
            click.echo(json.dumps({"method": "POST", "path": _form_path(plan.backend), "form": d["request"]},
                                  indent=2))

        return document, human
    batch._confirm(out, yes, "Submit this run?")
    record = make_record(plan, settings, client)
    result = submit(ctx, out, settings, client, plan, record)
    if not watch:
        def human(d):
            click.echo(d["run_id"])
            out.info(f"Submitted. Follow it with: pai edh runs watch {d['run_id']}")

        return result, human
    return follow_submitted(ctx, out, settings, client, result, target_from_plan(plan, settings, result), timeout_s)


def follow_submitted(ctx, out, settings, client, result: Mapping, target: WatchTarget, timeout_s: int | None):
    """``--watch`` after a submit: the run id on stdout, then the run followed to its end."""
    if out.as_json:
        _emit_event(out, None, "submitted", None, run_id=target.run_id, job_id=result.get("job_id"),
                    backend=target.backend)
    else:
        click.echo(target.run_id)
        _emit_event(out, None, "submitted", f"{_clock()} SUBMITTED")
    try:
        final = watch_runs(ctx, out, settings, client, [target], timeout_s)
    except BatchFailure as failure:
        failure.data = {**result, "type": "final", "final": failure.data}
        raise
    return {**result, "type": "final", "final": final}, None


def _form_path(backend: str) -> str:
    return f"{batch.API}/job" if backend == "batch" else "/api/containers/eks/job"


def _write_plan(path: Path, document: Mapping) -> None:
    path = path.expanduser()
    if path.is_symlink():
        raise BatchFailure(EXIT_USAGE, f"--plan-out {path}: refusing to write through a symbolic link")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise BatchFailure(EXIT_USAGE, f"--plan-out {path}: {exc.strerror}") from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, default=str)
        handle.write("\n")


def run_from_plan(ctx, plan_file: str, again: bool, watch: bool, watch_timeout: str | None, yes: bool,
                  as_json: bool) -> None:
    """``pai edh run --from-plan FILE``: post exactly the saved form (exit 8 when used or no longer ACTIVE)."""

    def body(out, settings, client):
        try:
            document = json.loads(Path(plan_file).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BatchFailure(EXIT_USAGE, f"--from-plan {plan_file}: not a readable plan ({exc})") from None
        if not isinstance(document, dict) or document.get("schema") != PLAN_SCHEMA:
            raise BatchFailure(EXIT_USAGE, f"--from-plan {plan_file}: not a pai edh run plan ({PLAN_SCHEMA})")
        catalog = load_catalog(_obj(ctx), settings)
        entry = catalog.entry(str((document.get("entry") or {}).get("id")))
        backend = document.get("backend")
        form = {str(k): str(v) for k, v in (document.get("request") or {}).items()}
        record = dict(document.get("record") or {})
        run_id = str(document.get("run_id") or "")
        check_run_name(run_id)
        if CATALOG_NEVER_SENT & set(form):
            raise BatchFailure(EXIT_USAGE, f"the plan holds fields that are never sent: {sorted(CATALOG_NEVER_SENT & set(form))}")
        _check_plan(document, form, run_id, backend)
        if record_path(run_id).exists():
            if not again:
                raise BatchFailure(EXIT_CONFLICT, f"this plan was submitted as {run_id}; --again submits it once more "
                                                  "with a new run id")
            run_id = new_run_id(entry.id, _taken_run_ids())
            form, record = _renamed(form, record, run_id, settings, client)
        if backend == "batch":
            revision = document.get("definition_revision") or {}
            active = [d for d in batch.visible_definitions(client, revision.get("name"))
                      if d.get("jobDefinitionArn") == revision.get("arn") and d.get("status", "ACTIVE") == "ACTIVE"]
            if not active:
                latest = max((d.get("revision") for d in batch.visible_definitions(client, revision.get("name"))
                              if isinstance(d.get("revision"), int)), default=None)
                replaced = f" (replaced by {latest})" if latest else ""
                raise BatchFailure(EXIT_CONFLICT, f"revision {revision.get('revision')} of {revision.get('name')} is "
                                                  f"INACTIVE{replaced}: plan again, or pai edh runs rerun <run> --latest")
        elif backend != "eks" or eks_backend() is None:
            raise BatchFailure(EXIT_USAGE, f"--from-plan: backend {backend!r} is not available in this CLI")
        out.info(f"plan      {plan_file}: {entry.id} on {backend} as {run_id}")
        batch._confirm(out, yes, "Submit this plan?")
        state = BackendState(backend, "ready", detail={
            "definition": (document.get("definition_revision") or {}).get("name"),
            "revision": (document.get("definition_revision") or {}).get("revision"),
            "definition_arn": (document.get("definition_revision") or {}).get("arn"),
            "queue": form.get("job_queue"), "image": (document.get("image") or {}).get("uri"),
            "contract": (document.get("image") or {}).get("contract"),
            "cluster": (document.get("eks") or {}).get("cluster"),
            "namespace": (document.get("eks") or {}).get("namespace")})
        plan = Plan(entry=entry, run_id=run_id, backend=backend, state=state, preset=str(record.get("preset") or ""),
                    values=dict(record.get("settings") or {}), inputs={}, max_runtime_s=int(
                        (record.get("limits") or {}).get("max_runtime_s") or form.get("execution_timeout") or 0),
                    attempts=int((record.get("limits") or {}).get("attempts") or 1),
                    env=json.loads(form.get("envVars") or "[]"), form=form, dependencies=[], parents=[],
                    price=dict(document.get("price") or {}), label=record.get("label"), created_at=_now())
        record.update({"run_id": run_id, "request": form, "state": "planned"})
        record.setdefault("edh", {})
        result = submit(ctx, out, settings, client, plan, record)
        if not watch:
            return result, lambda d: click.echo(d["run_id"])
        target = target_from_plan(plan, settings, result)
        target.records = (record.get("outputs") or {}).get("records_uri") if state.detail.get("contract") == "v1" else None
        target.outputs_uri = (record.get("outputs") or {}).get("uri")
        return follow_submitted(ctx, out, settings, client, result, target,
                                duration_s(watch_timeout, "--watch-timeout") if watch_timeout else None)

    batch._run(ctx, "run.from-plan", as_json, body)


def _check_plan(document: Mapping, form: Mapping, run_id: str, backend: str) -> None:
    """A plan is posted as saved, so it must still be the plan ``--dry-run`` wrote: one run id throughout, the
    revision it names, a readable environment and nothing that looks like a secret."""
    try:
        env = json.loads(form.get("envVars") or "[]")
    except ValueError:
        env = None
    if not isinstance(env, list) or not all(isinstance(e, Mapping) and set(e) == {"name", "value"} for e in env):
        raise BatchFailure(EXIT_USAGE, "the plan's envVars are not a list of {name, value}")
    values = {str(e["name"]): str(e["value"]) for e in env}
    problems = []
    if form.get("job_name") != run_id or values.get("PAI_RUN_ID") != run_id:
        problems.append("the run id differs between the plan, its job name and PAI_RUN_ID")
    if backend == "batch" and form.get("job_definition") != (document.get("definition_revision") or {}).get("arn"):
        problems.append("the job definition differs from the plan's revision")
    if any(looks_secret(v) for v in values.values()) or any(batch._SECRET_NAME.search(n) for n in values
                                                            if not n.startswith("PAI_")):
        problems.append("an environment value looks like a secret")
    if problems:
        raise BatchFailure(EXIT_USAGE, f"the plan was changed after --dry-run wrote it: {'; '.join(problems)}",
                           hint="Write it again: pai edh run ENTRY --dry-run --plan-out FILE")


def replace_env(env: list, updates: Mapping) -> list:
    """The environment list with these names set (in place where present, else appended)."""
    remaining = dict(updates)
    result = []
    for item in env:
        name = item.get("name")
        if name in remaining:
            result.append({"name": name, "value": remaining.pop(name)})
        else:
            result.append(dict(item))
    result.extend({"name": k, "value": v} for k, v in remaining.items())
    return result


def _renamed(form: Mapping, record: Mapping, run_id: str, settings, client, *, parents: list | None = None,
             rerun_of: str | None = None) -> tuple:
    """The same request under a new run id: job name, PAI_RUN_ID and fresh run metadata change, nothing else."""
    env = json.loads(form.get("envVars") or "[]")
    old_meta = {}
    for item in env:
        if item.get("name") == "PAI_RUN_META":
            try:
                old_meta = json.loads(item.get("value") or "{}")
            except ValueError:
                old_meta = {}
    commit, dirty = checkout_state()
    meta = run_meta(run_id, str(old_meta.get("preset") or record.get("preset") or ""),
                    parents if parents is not None else list(old_meta.get("parents") or []), old_meta.get("label"),
                    batch._user(settings, client), _now(), commit, dirty)
    env = replace_env(env, {"PAI_RUN_ID": run_id, "PAI_RUN_META": meta})
    new_form = dict(form)
    new_form["job_name"] = run_id
    new_form["envVars"] = json.dumps(env, separators=(",", ":"))
    new_record = json.loads(json.dumps(record, default=str))
    new_record.update({"run_id": run_id, "request": new_form, "created_at": iso(_now()), "rerun_of": rerun_of,
                       "state": "planned"})
    entry_id = (new_record.get("entry") or {}).get("id")
    outputs = dict(new_record.get("outputs") or {})
    if entry_id:
        if outputs.get("uri"):
            bucket = (split_s3(outputs["uri"]) or ("",))[0]
            outputs["uri"] = f"s3://{bucket}/{OUTPUTS_ROOT}{entry_id}/{run_id}/"
        outputs["prefix"] = f"{OUTPUTS_ROOT}{entry_id}/{run_id}/"
    outputs["expires_on"] = expires_on(_now(), settings)
    new_record["outputs"] = outputs
    new_record.pop("kept", None)
    new_record.pop("kind", None)
    new_record.setdefault("edh", {})
    new_record["edh"] = dict(new_record["edh"], job_id=None)
    return new_form, new_record


# =============================================================================================================
# `pai edh catalog`
# =============================================================================================================

def _quotes(settings, client, states: Mapping, out) -> dict:
    """One price per (instance type, Region) of the ready backends."""
    wanted = {}
    for per in states.values():
        for state in per.values():
            if state.ready and state.detail.get("instance_type"):
                wanted[(state.detail["instance_type"], state.detail.get("region"))] = None
    quotes = {}
    for (instance_type, region) in wanted:
        reasons: list = []
        quotes[(instance_type, region)] = price_quote(instance_type, region, settings, client, reasons)
        if quotes[(instance_type, region)] is None:
            out.warn(pricing.unknown_warning(instance_type, reasons))
    return quotes


def catalog_rows(catalog: Catalog, states: Mapping | None, quotes: Mapping, show_all: bool) -> list:
    rows = []
    for entry in sorted(catalog.entries.values(), key=lambda e: (e.category, e.id)):
        per = (states or {}).get(entry.id) or {}
        if not show_all and not entry.enabled_by_default and not any(s.ready for s in per.values()):
            continue
        cost = None
        for backend in entry.preferred:
            state = per.get(backend)
            if state is not None and state.ready:
                quote = quotes.get((state.detail.get("instance_type"), state.detail.get("region")))
                attempts = int(state.detail.get("attempts") or 1) if backend == "batch" else 1
                preset = entry.default_preset
                cost = cost_view(entry, preset, entry.preset_runtime_s(preset), attempts, quote)
                cost["backend"] = backend
                break
        rows.append({
            "id": entry.id, "title": entry.title, "category": entry.category, "maturity": entry.maturity,
            "enabled_by_default": entry.enabled_by_default, "default_preset": entry.default_preset,
            "backends": {b: (per[b].view() if b in per else {"state": "unknown"}) for b in BACKENDS},
            "cost": cost,
        })
    return rows


def _state_cell(row: Mapping, backend: str) -> str:
    state = row["backends"].get(backend) or {}
    return str(state.get("state") or "unknown").replace("not-deployed", "not deployed")


def _catalog_list(ctx, show_all: bool, as_json: bool) -> None:
    def body(out, settings, client):
        catalog = load_catalog(_obj(ctx), settings)
        states = None
        try:
            states = discover(ctx, settings, client, catalog, out, fresh=False)
        except (EdhNotLoggedIn, EdhConfigError) as exc:
            out.warn(f"readiness unknown: {batch._scrub(getattr(exc, 'message', None) or exc)}")
        quotes = _quotes(settings, client, states, out) if states else {}
        rows = catalog_rows(catalog, states, quotes, show_all)
        off = sorted(e.id for e in catalog.entries.values()
                     if not e.enabled_by_default and e.id not in {r["id"] for r in rows})
        prices = sorted({(q.instance_type, round(q.usd, 5), q.source) for q in quotes.values() if q is not None})
        data = {"cluster_id": getattr(settings, "cluster_id", None), "catalog_digest": catalog.digest,
                "lock": catalog.source, "entries": rows, "off_by_default": off, "pipelines": sorted(catalog.pipelines),
                "prices": [{"instance_type": t, "hourly": p, "currency": "USD", "source": s} for t, p, s in prices]}

        def human(d):
            digest = (d["catalog_digest"] or "")[:15]
            click.echo(f"EDH cluster {d['cluster_id'] or '<not set>'} · job catalog {digest}… · {_display_path(d['lock'])}")
            table = []
            for row in d["entries"]:
                cost = row["cost"]
                cell = "—"
                if cost and cost.get("expected") is not None:
                    cell = f"~{money(cost['expected'])}"
                elif cost and cost.get("cap") is not None:
                    cell = f"≤{money(cost['cap'])}"
                table.append({"id": row["id"], "category": row["category"], "batch": _state_cell(row, "batch"),
                              "eks": _state_cell(row, "eks"), "cost": cell, "maturity": row["maturity"]})
            batch._table(table, [("id", "ENTRY"), ("category", "CATEGORY"), ("batch", "BATCH"), ("eks", "EKS"),
                                 ("cost", "SMOKE COST"), ("maturity", "MATURITY")])
            if d["off_by_default"]:
                click.echo(f"Off by default: {', '.join(d['off_by_default'])} (pai edh catalog --all)")
            notes = []
            if d["pipelines"]:
                notes.append(f"Pipelines: {', '.join(d['pipelines'])}.")
            if d["prices"]:
                notes.append("Prices: " + ", ".join(f"{p['instance_type']} ${p['hourly']:.2f}/h On-Demand "
                                                    f"({pricing.SOURCE_LABELS.get(p['source'], p['source'])})"
                                                    for p in d["prices"]) + "; expected cost of the default preset.")
            if notes:
                click.echo(" ".join(notes))

        return data, human

    batch._run(ctx, "catalog.list", as_json, body)


def _display_path(source: str) -> str:
    root = checkout_root()
    try:
        return str(Path(source).resolve().relative_to(root.resolve())) if root else source
    except (ValueError, OSError):
        return source


_catalog_json = click.option("--json", "as_json", is_flag=True, help="Print one pai.edh/v1 JSON document.")


@click.group("catalog", invoke_without_command=True)
@click.option("--all", "show_all", is_flag=True, help="Also list the entries that are off by default.")
@_catalog_json
@click.pass_context
def catalog_group(ctx, show_all, as_json):
    """The PAI job catalog: what you can run here, on which backend, at what cost.

    \b
    pai edh catalog                     entries x backends x smoke cost x maturity
    pai edh catalog show isaac-lab-ppo  settings, presets, inputs, outputs, the portal card (--portal)
    pai edh run isaac-lab-ppo --watch   run one (smoke preset by default)
    """
    if ctx.invoked_subcommand is None:
        _catalog_list(ctx, show_all, as_json)


@catalog_group.command("list")
@click.option("--all", "show_all", is_flag=True, help="Also list the entries that are off by default.")
@_catalog_json
@click.pass_context
def catalog_list_cmd(ctx, show_all, as_json):
    """List the catalog entries with their readiness per backend and the cost of their default preset."""
    _catalog_list(ctx, show_all, as_json)


def entry_view(entry: Entry, per: Mapping | None) -> dict:
    return {
        "id": entry.id, "version": entry.version, "digest": entry.digest, "title": entry.title,
        "summary": entry.summary, "description": entry.description, "category": entry.category,
        "family": entry.family, "maturity": entry.maturity, "maturity_note": entry.maturity_note,
        "enabled_by_default": entry.enabled_by_default, "docs": entry.docs_path,
        "image": {"key": entry.image.get("key"), "contract": entry.contract, "requires_contract": entry.requires_contract},
        "resources": entry.resources, "backends": {b: (per or {}).get(b).view() if (per or {}).get(b) else
                                                   ({"state": "unknown"} if entry.declares(b) else {"state": NOT_DECLARED})
                                                   for b in BACKENDS},
        "preferred": entry.preferred,
        "presets": {name: {"settings": p.get("settings") or {}, "max_runtime_s": entry.preset_runtime_s(name),
                           "expected": p.get("expected"), "note": p.get("note")} for name, p in entry.presets.items()},
        "default_preset": entry.default_preset, "portal_preset": entry.portal_preset,
        "settings": {k: {"env": s.get("env"), "type": s.get("type"), "default": s.get("default"),
                         "flag": setting_flag(k, s), "help": entry.setting_help(k),
                         **{x: s[x] for x in ("min", "max", "choices", "required", "advanced", "unit") if x in s}}
                     for k, s in entry.settings.items()},
        "inputs": {k: {"flag": setting_flag(k, s), "kinds": s.get("kinds") or [], "format": s.get("format"),
                       "required": bool(s.get("required")), "help": entry.input_help(k)}
                   for k, s in entry.inputs.items()},
        "limits": {"max_runtime_s": entry.cap_s, "startup_allowance_s": entry.startup_s},
        "outputs": {"prefix": f"{OUTPUTS_ROOT}{entry.id}/<run id>/",
                    "artifacts": entry.outputs.get("artifacts") or []},
        "produces": entry.produces, "next": entry.next_hooks,
        "policy": {"allow_command_override": entry.allows_command_override,
                   "allow_unlisted_env": entry.allows_unlisted_env},
    }


def portal_card(entry: Entry, per: Mapping | None, settings) -> list:
    """The numbered card for EDH's portal (AWS Batch Containers > Launch Batch Job)."""
    batch_state_ = (per or {}).get("batch")
    detail = batch_state_.detail if batch_state_ is not None else {}
    definition = detail.get("definition") or f"<prefix>{entry.id}"
    queue = detail.get("queue") or "<prefix><component>"
    portal = entry.portal_preset
    default_s = entry.preset_runtime_s(portal)
    others = [p for p in entry.presets if p != portal]
    legacy = detail.get("contract") == "none"
    lines = [f"{entry.id} in the EDH portal (AWS Batch Containers > Launch Batch Job)",
             f"1. Job definition: {definition} (latest revision). Job queue: {queue}.",
             "   Another queue fails at the image pull after a cold start.",
             "2. Job name: letters, digits, '-' and '_' (for example jdoe-run-01)."]
    if legacy:
        lines.append(f"3. Execution timeout (seconds): always set it (empty means 24 hours); {default_s} for the "
                     f"{portal} shape. At most {entry.cap_s}.")
    else:
        timeout = f"3. Execution timeout (seconds): leave it empty for the {portal} defaults (the run stops itself " \
                  f"after {default_s} s)"
        if others:
            timeout += f"; type {entry.preset_runtime_s(others[0])} for the {others[0]} shape"
        lines.append(timeout + f". At most {entry.cap_s} (the entry's limit). 86400 counts as empty.")
    lines.append("4. Environment variables, only to change the defaults (never a secret; values are visible and "
                 "logged):")
    for name in others:
        values = " ".join(f"{entry.settings[k]['env']}={v}" for k, v in (entry.presets[name].get("settings") or {}).items()
                          if k in entry.settings)
        if values:
            lines.append(f"     {name} shape:  {values}")
    optional = [f"{s['env']}=<{k}>" if s.get("type") != "enum" else
                f"{s['env']}={'|'.join(str(c) for c in s.get('choices') or [])}"
                for k, s in entry.settings.items() if s.get("portal", True)]
    if optional:
        lines.append(f"     optional:    {'  '.join(optional)}")
    lines.append("5. Leave empty: Scheduling priority (it breaks the submit), Job attempts (it replaces the retry "
                 "rules), vCPUs, Memory, Command override, Consumable resources, Array size (the run refuses array "
                 "jobs), Dependencies.")
    lines.append(f"6. Results: s3://<checkpoints-bucket>/{OUTPUTS_ROOT}{entry.id}/<run id>/. The run id is in the "
                 "first log line (\"PAI_RUN ...\", see Info) and in `pai edh runs list --source portal`. Outputs are "
                 f"kept {DEFAULT_OUTPUTS_EXPIRE_DAYS} days." if not legacy else
                 "6. Results: outputs are kept for CLI runs only (this image has no run contract).")
    lines.append("7. Status and terminate: My Batch Jobs (widen the time range for older jobs). Logs: pai edh runs "
                 "logs <job id>, or the CloudWatch stream named in Info.")
    return lines


@catalog_group.command("show")
@click.argument("entry_id", metavar="ENTRY")
@click.option("--portal", is_flag=True, help="Print the numbered card for EDH's portal.")
@_catalog_json
@click.pass_context
def catalog_show_cmd(ctx, entry_id, portal, as_json):
    """Show one entry: settings, presets, inputs, outputs, backends and readiness."""

    def body(out, settings, client):
        catalog = load_catalog(_obj(ctx), settings)
        entry = catalog.entry(entry_id)
        per = None
        try:
            per = discover(ctx, settings, client, catalog, out, fresh=False).get(entry.id)
        except (EdhNotLoggedIn, EdhConfigError) as exc:
            out.warn(f"readiness unknown ({batch._scrub(getattr(exc, 'message', None) or exc)})")
        view = entry_view(entry, per)
        if portal:
            view["portal_card"] = portal_card(entry, per, settings) if entry.declares("batch") else []

        def human(v):
            if portal:
                if not v["portal_card"]:
                    click.echo(f"{entry.id} has no Batch backend, so it has no Batch portal card.")
                for line in v["portal_card"]:
                    click.echo(line)
                return
            click.echo(f"{v['id']}  {v['title']} · catalog v{v['version']} ({v['maturity']})")
            if v["summary"]:
                click.echo(v["summary"])
            if v["maturity_note"]:
                click.echo(f"note: {v['maturity_note']}")
            click.echo(f"category {v['category']} · family {v['family']} · image {v['image']['key']} (contract "
                       f"{v['image']['contract']})")
            res = v["resources"]
            click.echo(f"resources {res.get('gpus', 0)} GPU" + (f", {res['vcpus']} vCPUs" if res.get("vcpus") else "")
                       + (f", {res['memory_mib']} MiB" if res.get("memory_mib") else ""))
            for backend, state in v["backends"].items():
                reason = f" ({state['reason']})" if state.get("reason") else ""
                click.echo(f"{backend:<9}{state['state']}{reason}")
            click.echo("presets:")
            for name, p in v["presets"].items():
                values = ", ".join(f"{k}={x}" for k, x in p["settings"].items())
                mark = " (default)" if name == v["default_preset"] else ""
                click.echo(f"  {name}{mark}: {values or 'entry defaults'} · max {human_duration(p['max_runtime_s'])}")
            if v["settings"]:
                click.echo("settings:")
                for key, s in v["settings"].items():
                    click.echo(f"  {s['flag']:<22} {s['env']:<20} {s['type']:<8} {s['help']}".rstrip())
            if v["inputs"]:
                click.echo("inputs:")
                for key, s in v["inputs"].items():
                    kinds = f" ({', '.join(s['kinds'])})" if s["kinds"] else ""
                    click.echo(f"  {s['flag']:<22} {s['format']}{kinds} {s['help']}".rstrip())
            click.echo(f"outputs: s3://<checkpoints-bucket>/{v['outputs']['prefix']}")
            for item in v["outputs"]["artifacts"]:
                click.echo(f"  {item.get('name')}: {item.get('glob')}" + (f" ({item['kind']})" if item.get("kind")
                                                                        else ""))
            click.echo(f"run it: pai edh run {v['id']} --watch")

        return view, human

    batch._run(ctx, "catalog.show", as_json, body)


# =============================================================================================================
# pai edh catalog validate | compile (the compiler of pai.edh.catalog; the same code as python -m pai.edh.catalog)
# =============================================================================================================

def _compile_catalog(ctx, overlays, out, check, as_json, *, write: bool, command: str) -> None:
    """Compile the built-in catalog plus overlays; with ``write`` write the lock (or, with ``check``, compare it).
    Exit 0 ok, 2 usage (PyYAML missing, no checkout), 9 findings or a stale lock."""
    from pai.edh.catalog import compiler
    from pai.edh.catalog.errors import EXIT_CHECKS_FAILED, CatalogError
    from pai.edh.catalog.sources import LOCK_NAME, builtin_dir, catalog_settings, repo_root

    obj = _obj(ctx)
    json_mode = bool(as_json or obj.get("json") or os.environ.get("PAI_EDH_OUTPUT", "").strip().lower() == "json")
    try:
        chosen = [Path(o) for o in overlays] if overlays else list(catalog_settings().overlays)
        target = Path(out) if out else (chosen[-1] if chosen else builtin_dir()) / LOCK_NAME
        result = compiler.compile_catalog(overlays=chosen, root=repo_root(), previous=compiler.read_previous(target))
        stale, wrote = False, None
        if result.ok and write:
            if check:
                stale = not compiler.is_current(result.lock, target)
            else:
                wrote = str(compiler.write_lock(result.lock, target))
    except ImportError:
        error = {"code": "usage", "exit": EXIT_USAGE, "kind": "dependency",
                 "message": "compiling the catalog needs PyYAML", "hint": "pip install -e . (or pip install 'pyyaml>=6')"}
        if json_mode:
            output.emit(None, "json", command=command, error=error, ok=False)
        else:
            click.echo(f"error: {error['message']}\nhint: {error['hint']}", err=True)
        ctx.exit(EXIT_USAGE)
        return
    except CatalogError as exc:
        error = exc.error_info()
        if json_mode:
            output.emit(None, "json", command=command, error=error, ok=False)
        else:
            click.echo(f"error: {exc.message}" + (f"\nhint: {exc.hint}" if exc.hint else ""), err=True)
        ctx.exit(exc.exit_code)
        return
    code = 0 if result.ok and not stale else EXIT_CHECKS_FAILED
    data = {"ok": code == 0, "lock": str(target), "written": wrote, "stale": stale,
            "catalog_digest": (result.lock or {}).get("catalog_digest"),
            "findings": [f.as_dict() for f in result.findings]}
    if json_mode:
        error = None if code == 0 else {"code": "checks-failed", "exit": code, "kind": "stale" if stale else "validation",
                                        "message": f"{target} is stale" if stale else "the catalog has problems"}
        output.emit(data, "json", command=command, error=error, ok=code == 0)
    else:
        for finding in result.findings:
            click.echo(("error: " if finding.severity == "error" else "warning: ") + finding.text(), err=True)
        if stale:
            click.echo(f"error: {target} is stale: run pai edh catalog compile and commit the lock", err=True)
        elif wrote:
            click.echo(f"wrote {wrote} ({result.lock['catalog_digest']})")
        elif result.ok:
            click.echo("ok" + (f": {target} is current" if write and check else ""))
    if code:
        ctx.exit(code)


_overlay_option = click.option("--overlay", "overlays", multiple=True, metavar="DIR",
                               help="A team overlay directory (repeatable; default: edh.catalog.overlays).")


@catalog_group.command("validate")
@_overlay_option
@_catalog_json
@click.pass_context
def catalog_validate_cmd(ctx, overlays, as_json):
    """Check the catalog sources and overlays (schema, cross-field rules, secrets); writes nothing (needs PyYAML).

    Exit 0 when every source is valid, 9 with the findings (file, line and rule).
    """
    _compile_catalog(ctx, overlays, None, False, as_json, write=False, command="catalog.validate")


@catalog_group.command("compile")
@_overlay_option
@click.option("--out", default=None, metavar="FILE",
              help="The lock to write (default: edh-on-aws/catalog/catalog.lock.json, or <last overlay>/catalog.lock.json).")
@click.option("--check", is_flag=True, help="Write nothing; exit 9 when the lock on disk is not current (for CI).")
@_catalog_json
@click.pass_context
def catalog_compile_cmd(ctx, overlays, out, check, as_json):
    """Compile the catalog sources into the lock that Terraform and the CLI read (needs PyYAML).

    \b
    pai edh catalog compile                       the built-in lock (commit it)
    pai edh catalog compile --check               CI: is the committed lock current?
    pai edh catalog compile --overlay ../team-catalog --out ../team-catalog/catalog.lock.json
    """
    _compile_catalog(ctx, overlays, out, check, as_json, write=True, command="catalog.compile")


def register(group: click.Group) -> None:
    """Add ``catalog`` and ``run`` to the ``pai edh`` group.

    Another module may already have created a ``catalog`` group (for example with ``compile`` and ``validate``):
    its subcommands are kept and this group, which lists the entries when called without a subcommand, takes its
    place.
    """
    existing = group.commands.get("catalog")
    if isinstance(existing, click.Group) and existing is not catalog_group:
        for name, command in existing.commands.items():
            catalog_group.commands.setdefault(name, command)
    group.add_command(catalog_group)
    group.add_command(run_group)


if __name__ == "__main__":  # pragma: no cover
    sys.exit("run through the pai CLI: pai edh run --help")
