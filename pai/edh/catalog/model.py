"""The lock at run time: load it, verify it, and look at its entries (standard library only).

``load_lock`` finds the lock on the search path (``sources.find_lock``), refuses a lock that needs a newer CLI
(exit 2, "this catalog needs pai X or later"), and recomputes every digest, so a hand-edited or damaged lock is
refused before anything is submitted. ``Lock.entry`` raises ``UnknownEntry`` with a did-you-mean.

``Entry`` wraps one compiled entry with typed views: ``settings`` and ``inputs`` in catalog order, ``presets``,
the backends, the runtimes in seconds, the deployed-definition marker (``PAI_CATALOG``) and the help texts.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from pai.edh.catalog import canonical, values
from pai.edh.catalog.errors import LockError, UnknownEntry
from pai.edh.catalog.sources import cli_version, version_tuple  # noqa: F401 - part of this module's API

LOCK_SCHEMA = "pai.edh/job-catalog-lock-v1"
BACKENDS = ("batch", "eks", "local")


@dataclass(frozen=True)
class Setting:
    key: str
    spec: dict = field(repr=False)
    help: str | None = None

    env = property(lambda self: self.spec["env"])
    type = property(lambda self: self.spec["type"])
    default = property(lambda self: self.spec.get("default"))
    required = property(lambda self: bool(self.spec.get("required")))
    flag = property(lambda self: self.spec["flag"])
    advanced = property(lambda self: bool(self.spec.get("advanced")))
    portal = property(lambda self: self.spec.get("portal", True))
    choices = property(lambda self: list(self.spec.get("choices") or []))
    minimum = property(lambda self: self.spec.get("min"))
    maximum = property(lambda self: self.spec.get("max"))
    unit = property(lambda self: self.spec.get("unit"))

    def parse(self, text):
        """A typed value from command-line text. Raises ValueError naming the flag."""
        return values.parse_text(self.spec, text, key=self.flag)

    def check(self, value):
        return values.check_value(self.spec, value, key=self.flag)

    def render(self, value) -> str:
        return values.render(self.spec, value)


@dataclass(frozen=True)
class Input:
    key: str
    spec: dict = field(repr=False)
    help: str | None = None

    format = property(lambda self: self.spec["format"])
    kinds = property(lambda self: list(self.spec.get("kinds") or []))
    scopes = property(lambda self: list(self.spec.get("scopes") or []))
    required = property(lambda self: bool(self.spec.get("required")))
    default = property(lambda self: self.spec.get("default"))
    flag = property(lambda self: self.spec["flag"])
    derive = property(lambda self: self.spec.get("derive"))
    require = property(lambda self: list(self.spec.get("require") or []))
    local = property(lambda self: dict(self.spec.get("local") or {}))

    def env_names(self) -> list:
        if self.format == "bucket-prefix":
            return [self.spec["env_bucket"], self.spec["env_prefix"]]
        return [self.spec["env"]]


@dataclass(frozen=True)
class Preset:
    name: str
    settings: dict
    max_runtime_s: int
    expected_s: int | None
    expected_source: str
    note: str | None = None


class Entry:
    """One compiled catalog entry."""

    def __init__(self, entry_id: str, raw: dict, lock: "Lock | None" = None):
        self.id = entry_id
        self.raw = raw
        self.lock = lock
        self.compiled: dict = raw["compiled"]
        self.docs: dict = raw.get("docs") or {}

    def __repr__(self) -> str:
        return f"Entry({self.id!r}, v{self.version})"

    # identity
    version = property(lambda self: int(self.raw["version"]))
    digest = property(lambda self: self.raw["digest"])
    short_digest = property(lambda self: canonical.short(self.raw["digest"]))
    marker = property(lambda self: self.raw.get("marker") or f"v1/{self.version}/{self.short_digest}")
    origin = property(lambda self: self.raw.get("origin", "builtin"))
    extends = property(lambda self: self.raw.get("extends"))
    title = property(lambda self: self.docs.get("title", self.id))
    summary = property(lambda self: self.docs.get("summary", ""))
    maturity = property(lambda self: self.docs.get("maturity", "preview"))
    maturity_note = property(lambda self: self.docs.get("maturity_note"))
    family = property(lambda self: self.compiled.get("family"))
    category = property(lambda self: self.compiled["category"])
    enabled_by_default = property(lambda self: bool(self.compiled["enabled_by_default"]))
    replaced_by = property(lambda self: self.compiled.get("replaced_by"))

    # image and command
    image_key = property(lambda self: self.compiled["image"]["key"])
    contract = property(lambda self: self.compiled["image"]["contract"])
    requires_contract = property(lambda self: bool(self.compiled["image"]["requires_contract"]))
    requires_features = property(lambda self: list(self.compiled["image"]["requires_features"]))
    command = property(lambda self: list(self.compiled["entrypoint"]["cmd"]))
    entrypoint_override = property(lambda self: list(self.compiled["entrypoint"].get("entrypoint") or []) or None)

    # resources and backends
    resources = property(lambda self: dict(self.compiled["resources"]))
    gpus = property(lambda self: int(self.compiled["resources"].get("gpus", 0)))
    preferred = property(lambda self: list(self.compiled["backends"]["preferred"]))

    def backend(self, name: str) -> dict | None:
        value = self.compiled["backends"].get(name)
        return value if isinstance(value, dict) else None

    def declares(self, name: str) -> bool:
        return self.backend(name) is not None

    def offers(self, name: str) -> bool:
        """Declared and usable: a local backend must also be ``supported``."""
        spec = self.backend(name)
        return spec is not None and (name != "local" or bool(spec.get("supported")))

    @property
    def backends(self) -> list:
        return [name for name in BACKENDS if self.declares(name)]

    batch_component = property(lambda self: (self.backend("batch") or {}).get("component"))
    retry_on_host_failure = property(lambda self: bool((self.backend("batch") or {}).get("retry_on_host_failure")))
    eks_pool = property(lambda self: (self.backend("eks") or {}).get("pool"))

    # settings, inputs, presets
    @property
    def settings(self) -> list:
        help_texts = (self.docs.get("help") or {}).get("settings") or {}
        return [Setting(key, self.compiled["settings"][key], help_texts.get(key))
                for key in self.compiled["order"]["settings"]]

    def setting(self, key: str) -> Setting | None:
        spec = self.compiled["settings"].get(key)
        if spec is None:
            return None
        return Setting(key, spec, ((self.docs.get("help") or {}).get("settings") or {}).get(key))

    @property
    def inputs(self) -> list:
        help_texts = (self.docs.get("help") or {}).get("inputs") or {}
        return [Input(key, self.compiled["inputs"][key], help_texts.get(key)) for key in self.compiled["order"]["inputs"]]

    def input(self, key: str) -> Input | None:
        spec = self.compiled["inputs"].get(key)
        if spec is None:
            return None
        return Input(key, spec, ((self.docs.get("help") or {}).get("inputs") or {}).get(key))

    @property
    def presets(self) -> list:
        return [self.preset(name) for name in self.compiled["order"]["presets"]]

    def preset(self, name: str | None = None) -> Preset:
        name = name or self.default_preset
        spec = self.compiled["presets"].get(name)
        if spec is None:
            raise UnknownEntry(f"{self.id} has no preset {name!r}; presets: {', '.join(self.compiled['order']['presets'])}",
                               kind="unknown-preset")
        derived = self.compiled["derived"]["presets"][name]
        return Preset(name, dict(spec["settings"]), derived["max_runtime_s"], derived["expected_s"],
                      spec["expected"]["source"], (self.docs.get("preset_notes") or {}).get(name))

    default_preset = property(lambda self: self.compiled["default_preset"])
    portal_preset = property(lambda self: self.compiled["portal_preset"])

    # limits
    max_runtime_s = property(lambda self: int(self.compiled["derived"]["runtime"]["max_runtime_s"]))
    startup_s = property(lambda self: int(self.compiled["derived"]["runtime"]["startup_s"]))
    upload_grace_s = property(lambda self: self.compiled["derived"]["runtime"]["upload_grace_s"])
    default_runtime_s = property(lambda self: int(self.compiled["derived"]["runtime"]["default_runtime_s"]))

    # the rest
    constants = property(lambda self: dict(self.compiled["constants"]))
    constant_groups = property(lambda self: dict(self.compiled["constant_groups"]))
    reads_constants = property(lambda self: list(self.compiled["reads_constants"]))
    rules = property(lambda self: list(self.compiled["rules"]))
    produces = property(lambda self: list(self.compiled["produces"]))
    produced_kinds = property(lambda self: [p["kind"] for p in self.compiled["produces"]])
    next_hooks = property(lambda self: list(self.compiled["next"]))
    secrets = property(lambda self: dict(self.compiled["secrets"]))
    outputs = property(lambda self: dict(self.compiled["outputs"]))
    allow_command_override = property(lambda self: bool(self.compiled["policy"]["allow_command_override"]))
    allow_unlisted_env = property(lambda self: bool(self.compiled["policy"]["allow_unlisted_env"]))
    contract_template = property(lambda self: self.compiled["derived"]["contract"])
    portal_env = property(lambda self: list(self.compiled["derived"]["portal_env"]))

    def help(self, key: str) -> str | None:
        texts = self.docs.get("help") or {}
        for section in ("settings", "inputs", "secrets"):
            if key in (texts.get(section) or {}):
                return texts[section][key]
        return None

    def flags(self) -> dict:
        """``{flag: ("setting" | "input", key)}`` in catalog order (booleans also get ``--no-<flag>``)."""
        out = {}
        for setting in self.settings:
            out[setting.flag] = ("setting", setting.key)
            if setting.type == "boolean":
                out["--no-" + setting.flag[2:]] = ("setting", setting.key)
        for item in self.inputs:
            out[item.flag] = ("input", item.key)
        return out

    def needs_aws_locally(self) -> bool:
        """Whether a local run needs AWS credentials whatever its inputs: the entry says so, or it reads an archive
        constant. A bound S3 input needs them too (checked per run)."""
        local = self.backend("local") or {}
        return bool(local.get("requires_aws")) or bool(self.reads_constants)


@dataclass(frozen=True)
class Pipeline:
    id: str
    raw: dict

    version = property(lambda self: int(self.raw["version"]))
    digest = property(lambda self: self.raw["digest"])
    title = property(lambda self: (self.raw.get("docs") or {}).get("title", self.id))
    enabled_by_default = property(lambda self: bool(self.raw.get("enabled_by_default")))
    compiled = property(lambda self: self.raw["compiled"])
    steps = property(lambda self: dict(self.raw["compiled"]["steps"]))
    order = property(lambda self: list(self.raw["compiled"]["order"]["steps"]))
    params = property(lambda self: dict(self.raw["compiled"]["params"]))

    def entries(self) -> list:
        return [self.raw["compiled"]["steps"][s]["entry"] for s in self.order]


class Lock:
    """A loaded and verified lock."""

    def __init__(self, data: dict, path: Path | None = None):
        self.data = data
        self.path = Path(path) if path else None
        self.entries = {eid: Entry(eid, raw, self) for eid, raw in (data.get("entries") or {}).items()}
        self.pipelines = {pid: Pipeline(pid, raw) for pid, raw in (data.get("pipelines") or {}).items()}

    schema = property(lambda self: self.data.get("schema"))
    catalog_digest = property(lambda self: self.data.get("catalog_digest"))
    min_cli_version = property(lambda self: self.data.get("min_cli_version"))
    generated_by = property(lambda self: self.data.get("generated_by"))
    base = property(lambda self: self.data.get("base"))
    images = property(lambda self: dict(self.data.get("images") or {}))
    scopes = property(lambda self: dict(self.data.get("scopes") or {}))
    kinds = property(lambda self: dict(self.data.get("kinds") or {}))
    adoption_values = property(lambda self: dict(self.data.get("adoption_values") or {}))
    disabled = property(lambda self: list(self.data.get("disabled") or []))

    def ids(self, *, enabled_by_default: bool | None = None) -> list:
        return [eid for eid, e in self.entries.items()
                if enabled_by_default is None or e.enabled_by_default == enabled_by_default]

    def entry(self, entry_id: str) -> Entry:
        found = self.entries.get(entry_id)
        if found is not None:
            return found
        hint = None
        if entry_id in self.pipelines:
            hint = f"{entry_id} is a pipeline: pai edh pipeline run {entry_id}"
        elif entry_id in self.disabled:
            hint = f"{entry_id} is disabled by this team's overlay"
        close = difflib.get_close_matches(entry_id, list(self.entries), n=1, cutoff=0.6)
        mean = f"; did you mean {close[0]}?" if close else ""
        raise UnknownEntry(f"unknown catalog entry {entry_id!r}{mean} List: pai edh catalog", hint=hint)

    def pipeline(self, pipeline_id: str) -> Pipeline:
        found = self.pipelines.get(pipeline_id)
        if found is not None:
            return found
        close = difflib.get_close_matches(pipeline_id, list(self.pipelines), n=1, cutoff=0.6)
        mean = f"; did you mean {close[0]}?" if close else ""
        raise UnknownEntry(f"unknown pipeline {pipeline_id!r}{mean} List: pai edh pipeline list", kind="unknown-pipeline")

    def producers(self, kind: str) -> list:
        return [self.entries[eid] for eid in (self.kinds.get(kind) or {}).get("producers") or [] if eid in self.entries]

    def consumers(self, kind: str) -> list:
        return [self.entries[eid] for eid in (self.kinds.get(kind) or {}).get("consumers") or [] if eid in self.entries]


def verify(data: dict, *, cli: str | None = None) -> None:
    """Refuse a lock that is not a v1 lock, needs a newer CLI, or does not match its own digests."""
    if not isinstance(data, dict) or data.get("schema") != LOCK_SCHEMA:
        found = data.get("schema") if isinstance(data, dict) else type(data).__name__
        raise LockError(f"unknown job catalog lock format {found!r}: this pai reads {LOCK_SCHEMA}",
                        hint="Update your checkout, or recompile the lock: pai edh catalog compile")
    have = cli or cli_version()
    need = data.get("min_cli_version") or "0.0.0"
    if version_tuple(need) > version_tuple(have) and have != "0.0.0":
        raise LockError(f"this catalog needs pai {need} or later (you have {have}): update your checkout.")
    damaged = []
    for section in ("entries", "pipelines"):
        items = data.get(section)
        if not isinstance(items, dict):
            raise LockError(f"the job catalog lock has no {section}: recompile it with pai edh catalog compile")
        for item_id, item in items.items():
            try:
                ok = isinstance(item, dict) and canonical.digest(item["compiled"]) == item.get("digest")
            except (KeyError, ValueError, TypeError):
                ok = False
            if not ok:
                damaged.append(item_id)
    if damaged:
        raise LockError(f"the job catalog lock does not match its digests ({', '.join(sorted(damaged))}): it was "
                        "edited by hand or is damaged", hint="Recompile it: pai edh catalog compile")
    try:
        if canonical.catalog_digest(data) != data.get("catalog_digest"):
            raise LockError("the job catalog lock's catalog_digest does not match its contents",
                            hint="Recompile it: pai edh catalog compile")
    except (KeyError, TypeError, ValueError):
        raise LockError("the job catalog lock is incomplete", hint="Recompile it: pai edh catalog compile") from None


def parse_lock(data: Any, path: Path | str | None = None, *, cli: str | None = None) -> Lock:
    verify(data, cli=cli)
    return Lock(data, Path(path) if path else None)


def load_lock(path: Path | str | None = None, *, settings=None, environ: Mapping | None = None,
              root: Path | None = None, cli: str | None = None) -> Lock:
    """Find, read and verify the lock (search path in ``pai.edh.catalog.sources``)."""
    from pai.edh.catalog.sources import find_lock

    found = find_lock(path, settings, environ, root)
    try:
        data = json.loads(found.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LockError(f"cannot read the job catalog lock {found} ({exc.strerror or exc})") from None
    except ValueError as exc:
        raise LockError(f"the job catalog lock {found} is not valid JSON ({exc})",
                        hint="Recompile it: pai edh catalog compile") from None
    return parse_lock(data, found, cli=cli)


def validate_lock_file(path: Path | str, registry=None) -> list:
    """Full validation of a lock file against ``lock.v1.schema.json`` plus the digest checks (for ``doctor``)."""
    from pai.edh.catalog.errors import Finding
    from pai.edh.catalog.schema import Registry
    from pai.edh.catalog.sources import schema_dir

    label = Path(path).name
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [Finding(label, "lock", f"cannot read the lock ({exc})")]
    registry = registry or Registry.from_dir(schema_dir())
    findings = [Finding(label, "lock", message, pointer)
                for pointer, message in registry.validate(data, "urn:pai:edh:job-catalog-v1:lock")]
    try:
        verify(data)
    except LockError as exc:
        findings.append(Finding(label, "lock", exc.message))
    return findings
