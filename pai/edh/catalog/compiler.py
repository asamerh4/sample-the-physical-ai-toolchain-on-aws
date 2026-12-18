"""The catalog compiler: YAML sources to one canonical lock (``catalog.lock.json``).

One normalizer for every reader: Terraform, the EKS front door, the CLI and the docs read only the lock, and the lock
carries every entry already normalized (defaults filled in, ``extends`` merged, ``cmd_from`` and
``constants_from`` imported) together with the values derived from it (runtimes in seconds, the portal preset's
environment, the run-contract template).

Steps:

1. Read the built-in directory and each overlay directory (strict YAML, one kind per file location).
2. Merge the catalog parts: image keys, read scopes and artifact kinds; overlays add or replace image keys and
   scopes, and disable built-ins.
3. Resolve ``extends`` (depth at most 2, no cycles): maps merge recursively, lists replace, a backend set to
   ``false`` is removed, nothing else is deleted. The child sets ``id``, ``version`` and ``title``.
4. Validate every merged entry against the workload schema and the semantic rules (``validate``).
5. Split the documentation texts (title, summary, description, docs, maturity, maturity note, help texts, preset
   notes) from the rest. Only the rest, ``compiled``, is covered by the entry digest, so editing a text never
   creates a new job-definition revision.
6. Compute the digests, the kinds' producers and consumers, the catalog digest; check pipelines.
7. Refuse a changed digest whose version did not increase (against the previous lock, normally the file being
   replaced).

Rules for the future: ``job-catalog-v1`` grows only by optional fields, and a field added later is written to
``compiled`` only when a source sets it, so existing digests stay stable.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pai.edh.catalog import canonical, names, validate, values
from pai.edh.catalog.errors import Finding
from pai.edh.catalog.schema import Registry, SchemaError
from pai.edh.catalog.sources import (
    SourceDoc, builtin_dir, cli_version, display_path, read_layer, repo_root, version_tuple,
)

API_VERSION = "pai.edh/job-catalog-v1"
LOCK_SCHEMA = "pai.edh/job-catalog-lock-v1"
WORKLOAD_SCHEMA = "urn:pai:edh:job-catalog-v1:workload"
CATALOG_SCHEMA = "urn:pai:edh:job-catalog-v1:catalog"
OVERLAY_SCHEMA = "urn:pai:edh:job-catalog-v1:overlay"
PIPELINE_SCHEMA = "urn:pai:edh:job-catalog-v1:pipeline"
LOCK_SCHEMA_ID = "urn:pai:edh:job-catalog-v1:lock"
# The oldest CLI that understands every v1 feature; a feature added later maps to the version that added it.
MIN_CLI_VERSION = "0.1.0"
FEATURE_VERSIONS: dict = {}
MAX_EXTENDS_DEPTH = 2
DOC_FIELDS = ("title", "summary", "description", "docs", "maturity", "maturity_note")
DEFAULT_POOL = "gpu"


@dataclass
class CompileResult:
    lock: dict | None
    findings: list = field(default_factory=list)
    builtin_digest: str | None = None

    @property
    def errors(self) -> list:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list:
        return [f for f in self.findings if f.severity != "error"]

    @property
    def ok(self) -> bool:
        return self.lock is not None and not self.errors


def merge(base, over):
    """Maps merge recursively (the base's key order first); everything else, lists included, is replaced."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            out[key] = merge(out[key], value) if key in out else copy.deepcopy(value)
        return out
    return copy.deepcopy(over)


def _esc(token) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def _resolve_pointer(document, pointer: str):
    node = document
    for token in [t for t in pointer.split("/") if t]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise KeyError(pointer)
    return node


@dataclass
class _Entry:
    id: str
    doc: SourceDoc
    chain: list                    # [own source, parent source, ...]
    merged: dict | None = None
    compiled: dict | None = None
    docs: dict | None = None
    ok: bool = True


class _Compilation:
    def __init__(self, layers: list, root: Path | None, registry: Registry):
        self.layers = layers
        self.root = root
        self.registry = registry
        self.findings: list = []
        self.images: dict = {}
        self.scopes: dict = {}
        self.kinds: dict = {}
        self.disabled: list = []
        self.requires_base: str | None = None
        self.entries: dict = {}          # id -> _Entry (every source, disabled ones included)
        self.pipelines: dict = {}        # id -> SourceDoc
        self.imports: dict = {}          # repository path -> sha256 of imported files

    # ------------------------------------------------------------------------------------------------ helpers
    def add(self, source, rule, message, pointer="", severity="error", line=None):
        if isinstance(source, SourceDoc):
            line = line if line is not None else source.line(pointer)
            source = source.rel
        finding = Finding(str(source), rule, message, pointer, line, severity)
        if finding not in self.findings:
            self.findings.append(finding)

    def add_for(self, entry: _Entry, pointer, rule, message, severity="error"):
        """Attribute a finding on a merged entry to the file in its chain that defines the pointer."""
        for doc in entry.chain:
            if doc.defines(pointer):
                self.add(doc, rule, message, pointer, severity)
                return
        self.add(entry.doc, rule, message, pointer, severity)

    def schema(self, doc_or_data, schema_id, *, source: SourceDoc | None = None, entry: _Entry | None = None) -> bool:
        data = doc_or_data.data if isinstance(doc_or_data, SourceDoc) else doc_or_data
        problems = self.registry.validate(data, schema_id)
        for pointer, message in problems:
            if entry is not None:
                self.add_for(entry, pointer, "schema", message)
            else:
                self.add(source or doc_or_data, "schema", message, pointer)
        return not problems

    # -------------------------------------------------------------------------------------------------- steps
    def run(self) -> None:
        self.collect_heads()
        self.collect_sources()
        for entry in self.entries.values():
            self.resolve(entry)
        context = validate.Context(images=self.images, scopes=self.scopes, kinds=self.kinds,
                                   entries={e.id: e.compiled for e in self.entries.values() if e.compiled},
                                   root=self.root)
        for entry in self.output_entries():
            if entry.compiled is None:
                continue
            for pointer, rule, message, severity in validate.check_entry(entry.compiled, context):
                self.add_for(entry, pointer, rule, message, severity)
                if severity == "error":
                    entry.ok = False
            problems = canonical.canonical_problems(entry.compiled)
            for pointer, message in problems:
                self.add_for(entry, pointer, "canonical", message)
                entry.ok = False

    def output_entries(self) -> list:
        return [e for e in self.entries.values() if e.id not in self.disabled]

    def collect_heads(self) -> None:
        for layer in self.layers:
            head = layer.head
            if head is None:
                continue
            schema_id = CATALOG_SCHEMA if layer.layer == "builtin" else OVERLAY_SCHEMA
            if not self.schema(head, schema_id):
                continue
            data = head.data
            for key, spec in (data.get("images") or {}).items():
                self.check_image(head, key, spec)
                self.images[key] = spec
            for key, spec in (data.get("scopes") or {}).items():
                self.check_scope(head, key, spec)
                self.scopes[key] = spec
            for key, spec in (data.get("kinds") or {}).items():
                self.kinds[key] = {"attributes": list(spec.get("attributes") or []), "doc": spec.get("doc")}
            if layer.layer == "overlay":
                self.disabled += [d for d in data.get("disable") or [] if d not in self.disabled]
                self.requires_base = data.get("requires_base_digest") or self.requires_base

    def check_image(self, head: SourceDoc, key: str, spec: dict) -> None:
        pointer = f"/images/{_esc(key)}"
        repository = spec.get("repository", "")
        rest = repository[len("{project}"):] if repository.startswith("{project}") else repository
        if names.placeholders(rest):
            self.add(head, "placeholders", "image repositories may use {project} as their first part only",
                     f"{pointer}/repository")
        for name in ("tag", "python"):
            if names.placeholders(spec.get(name, "")):
                self.add(head, "placeholders", f"placeholders are not allowed in {name}", f"{pointer}/{name}")
        literal = names.environment_literal(repository)
        if literal:
            self.add(head, "image", f"the repository holds {literal}; repositories are <project>/<name>",
                     f"{pointer}/repository")
        if "tag_pattern" in spec:
            try:
                names.compile_pattern(spec["tag_pattern"])
            except Exception as exc:  # noqa: BLE001 - re.error
                self.add(head, "image", f"tag_pattern is not a valid regular expression ({exc})", f"{pointer}/tag_pattern")

    def check_scope(self, head: SourceDoc, key: str, spec: dict) -> None:
        bucket = spec.get("bucket", "")
        name = names.whole_placeholder(bucket)
        if name is None or not (name in names.BUCKET_PLACEHOLDERS or names.adoption_name(name)):
            self.add(head, "scopes", "a scope's bucket is a deploy-time placeholder ({foundation.datasets_bucket}, "
                                     "{foundation.models_bucket}, {outputs.bucket} or {adoption.<name>}); the deployment "
                                     "resolves it", f"/scopes/{_esc(key)}/bucket")

    def collect_sources(self) -> None:
        builtin_ids, builtin_pipelines = set(), set()
        for layer in self.layers:
            for doc in layer.entries:
                eid = doc.data["id"]
                if eid in self.entries:
                    self.add(doc, "ids", f"entry id {eid!r} is already defined by {self.entries[eid].doc.rel}"
                                         + ("; derive a new id with extends instead" if layer.layer == "overlay" else ""),
                             "/id")
                    continue
                self.entries[eid] = _Entry(eid, doc, [doc])
                if layer.layer == "builtin":
                    builtin_ids.add(eid)
            for doc in layer.pipelines:
                pid = doc.data["id"]
                if pid in self.pipelines:
                    self.add(doc, "ids", f"pipeline id {pid!r} is already defined by {self.pipelines[pid].rel}", "/id")
                    continue
                self.pipelines[pid] = doc
                if layer.layer == "builtin":
                    builtin_pipelines.add(pid)
        for pid, doc in self.pipelines.items():
            if pid in self.entries:
                self.add(doc, "ids", f"{pid!r} is also an entry id; pipelines and entries need distinct ids", "/id")
        for layer in self.layers:
            if layer.layer != "overlay" or layer.head is None:
                continue
            for index, name in enumerate(layer.head.data.get("disable") or []):
                if name not in builtin_ids and name not in builtin_pipelines:
                    self.add(layer.head, "overlays", f"disable names {name!r}, which is not a built-in entry or pipeline",
                             f"/disable/{index}")

    def resolve(self, entry: _Entry) -> None:
        """Follow ``extends``, merge, validate the schema, normalize."""
        chain = [entry.doc]
        doc = entry.doc
        while "extends" in doc.data:
            parent_id = doc.data["extends"]
            if parent_id in [d.data.get("id") for d in chain]:
                self.add(doc, "extends", f"extends forms a cycle ({' -> '.join(d.data['id'] for d in chain)} -> {parent_id})",
                         "/extends")
                entry.ok = False
                return
            parent = self.entries.get(parent_id)
            if parent is None:
                if not any(parent_id in layer.broken for layer in self.layers):
                    self.add(doc, "extends", f"extends names the unknown entry {parent_id!r}", "/extends")
                entry.ok = False  # a parent that could not be read is reported once, at its own file
                return
            chain.append(parent.doc)
            if len(chain) - 1 > MAX_EXTENDS_DEPTH:
                self.add(entry.doc, "extends", f"extends is at most {MAX_EXTENDS_DEPTH} levels deep "
                                               f"({' -> '.join(d.data['id'] for d in chain)})", "/extends")
                entry.ok = False
                return
            doc = parent.doc
        entry.chain = chain
        if len(chain) > 1:
            for key in ("id", "version", "title"):
                if key not in entry.doc.data:
                    self.add(entry.doc, "extends", f"an entry with extends must set {key} itself", "")
                    entry.ok = False
        merged = copy.deepcopy(chain[-1].data)
        for source in reversed(chain[:-1]):
            merged = merge(merged, source.data)
        merged.pop("extends", None)
        entry.merged = merged
        if not entry.ok or not self.schema(merged, WORKLOAD_SCHEMA, entry=entry):
            entry.ok = False
            return
        entry.compiled, entry.docs = self.normalize(entry, merged)

    # -------------------------------------------------------------------------------------------- normalizing
    def import_json(self, entry: _Entry, field_pointer: str, reference: str):
        path_text, _, pointer = reference.partition("#")
        if Path(path_text).is_absolute() or ".." in Path(path_text).parts:
            self.add_for(entry, field_pointer, "imports", "imports are repository paths inside the checkout")
            return None
        if self.root is None:
            self.add_for(entry, field_pointer, "imports", "imports need the PAI checkout")
            return None
        path = Path(self.root) / path_text
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            self.add_for(entry, field_pointer, "imports", f"{path_text} does not exist")
            return None
        except ValueError as exc:
            self.add_for(entry, field_pointer, "imports", f"{path_text} is not valid JSON ({exc})")
            return None
        try:
            value = _resolve_pointer(document, pointer)
        except KeyError:
            self.add_for(entry, field_pointer, "imports", f"{reference} does not resolve")
            return None
        self.imports[Path(path_text).as_posix()] = canonical.file_sha256(path)
        return value

    def normalize(self, entry: _Entry, merged: dict) -> tuple:
        e = copy.deepcopy(merged)
        for key in ("apiVersion", "kind"):
            e.pop(key, None)
        docs = {name: e.pop(name) for name in DOC_FIELDS if name in e}
        docs["help"] = {"settings": {}, "inputs": {}, "secrets": {}}
        docs["preset_notes"] = {}

        entrypoint = e.setdefault("entrypoint", {})
        if "cmd_from" in entrypoint:
            command = self.import_json(entry, "/entrypoint/cmd_from", entrypoint.pop("cmd_from"))
            if not (isinstance(command, list) and all(isinstance(x, str) for x in command)):
                if command is not None:
                    self.add_for(entry, "/entrypoint/cmd_from", "imports", "cmd_from must point at a list of strings")
                entry.ok = False
                command = []
            for pointer, message in self.registry.validate(command, WORKLOAD_SCHEMA + "#/$defs/entrypoint/properties/cmd"):
                self.add_for(entry, "/entrypoint/cmd_from", "imports", f"the imported command{pointer}: {message}")
                entry.ok = False
            entrypoint["cmd"] = command
        entrypoint.setdefault("cmd", [])
        constants = e.setdefault("constants", {})
        if "constants_from" in e:
            imported = self.import_json(entry, "/constants_from", e.pop("constants_from"))
            if not (isinstance(imported, list) and all(isinstance(x, dict) and set(x) == {"name", "value"}
                                                       and isinstance(x["name"], str) and isinstance(x["value"], str)
                                                       for x in imported)):
                if imported is not None:
                    self.add_for(entry, "/constants_from", "imports", "constants_from must point at a list of "
                                                                      "{name, value} strings")
                entry.ok = False
                imported = []
            for item in imported:
                if item["name"] in constants:
                    self.add_for(entry, "/constants_from", "imports", f"{item['name']} is both imported and set in "
                                                                      "constants")
                    entry.ok = False
                constants.setdefault(item["name"], item["value"])
            for pointer, message in self.registry.validate(constants, WORKLOAD_SCHEMA + "#/properties/constants"):
                self.add_for(entry, "/constants_from", "imports", f"the imported constants{pointer}: {message}")
                entry.ok = False
        e.setdefault("enabled_by_default", False)
        image = e["image"]
        image.setdefault("contract", "v1")
        image.setdefault("requires_features", [])
        image.setdefault("requires_contract", bool(entrypoint.get("entrypoint")))
        if entrypoint.get("entrypoint") and not image["requires_contract"] and image["contract"] == "v1":
            image["requires_contract"] = True  # the override travels in the run contract on every backend
        backends = e["backends"]
        for name in ("batch", "eks", "local"):
            backends.setdefault(name, False)
        if isinstance(backends["batch"], dict):
            backends["batch"].setdefault("retry_on_host_failure", False)
        if isinstance(backends["eks"], dict):
            backends["eks"].setdefault("pool", DEFAULT_POOL)
        if isinstance(backends["local"], dict):
            local = backends["local"]
            local.setdefault("supported", True)
            local.setdefault("requires_aws", False)
            if "min_gpu_memory_gib" not in local and "gpu_memory_min_gib" in e["resources"]:
                local["min_gpu_memory_gib"] = e["resources"]["gpu_memory_min_gib"]
            local.setdefault("collect", [])
            local.setdefault("dev_mounts", [])
        if "preferred" not in backends:
            # The declared cloud backends in their default order; an entry without any is refused by the validator.
            backends["preferred"] = [name for name in ("batch", "eks") if isinstance(backends[name], dict)] or ["batch"]
        for name in ("settings", "constant_groups", "inputs", "secrets"):
            e.setdefault(name, {})
        for name in ("reads_constants", "rules", "produces", "next"):
            e.setdefault(name, [])
        for key, spec in e["settings"].items():
            if "help" in spec:
                docs["help"]["settings"][key] = spec.pop("help")
            spec.setdefault("required", False)
            spec.setdefault("flag", names.default_flag(key))
            spec.setdefault("advanced", False)
            spec.setdefault("portal", True)
            if spec["type"] == "boolean":
                spec.setdefault("format", "01")
        for key, spec in e["inputs"].items():
            if "help" in spec:
                docs["help"]["inputs"][key] = spec.pop("help")
            spec.setdefault("kinds", [])
            spec.setdefault("scopes", [])
            spec.setdefault("required", False)
            spec.setdefault("flag", names.default_flag(key))
        for key, spec in e["secrets"].items():
            if "help" in spec:
                docs["help"]["secrets"][key] = spec.pop("help")
            spec.setdefault("required", False)
        for key, spec in e["constant_groups"].items():
            spec.setdefault("required", False)
        for pname, preset in e["presets"].items():
            if "note" in preset:
                docs["preset_notes"][pname] = preset.pop("note")
            preset.setdefault("settings", {})
            preset.setdefault("expected", {"duration": None, "source": "unknown"})
            preset["expected"].setdefault("duration", None)
        e.setdefault("portal_preset", e["default_preset"])
        outputs = e.setdefault("outputs", {})
        outputs.setdefault("env", {})
        outputs.setdefault("collect_on_failure", [])
        outputs.setdefault("artifacts", [])
        policy = e.setdefault("policy", {})
        policy.setdefault("allow_command_override", False)
        policy.setdefault("allow_unlisted_env", False)
        e["order"] = {"settings": list(e["settings"]), "inputs": list(e["inputs"]), "presets": list(e["presets"]),
                      "constants": list(constants)}
        return e, docs

    # --------------------------------------------------------------------------------------------- deriving
    def derive(self, entry: dict) -> dict:
        limits = entry["limits"]
        max_s = names.duration_seconds(limits["max_runtime"])
        startup_s = names.duration_seconds(limits["startup_allowance"])
        grace_s = names.duration_seconds(limits["upload_grace"]) if limits.get("upload_grace") else None
        presets = {name: {"max_runtime_s": names.duration_seconds(p["max_runtime"]),
                          "expected_s": names.duration_seconds(p["expected"]["duration"])
                          if p["expected"].get("duration") else None}
                   for name, p in entry["presets"].items()}
        portal = entry["presets"][entry["portal_preset"]]
        portal_env = []
        for key in entry["order"]["settings"]:
            spec = entry["settings"][key]
            value = portal["settings"].get(key, spec.get("default"))
            if value is None:
                continue
            portal_env.append({"name": spec["env"], "value": values.render(spec, value)})
        input_defaults = [{"name": spec["env"], "value": spec["default"]}
                          for key in entry["order"]["inputs"]
                          for spec in [entry["inputs"][key]]
                          if spec.get("default") and spec["format"] != "bucket-prefix"]
        input_env = [name for key in entry["order"]["inputs"]
                     for name in validate.env_names_of_input(entry["inputs"][key])]
        setting_env = [entry["settings"][key]["env"] for key in entry["order"]["settings"]]
        adoption = set()
        for value in list(entry["constants"].values()) + [i.get("default", "") for i in entry["inputs"].values()]:
            name = names.whole_placeholder(value)
            if name and names.adoption_name(name):
                adoption.add(names.adoption_name(name))
        outputs = entry["outputs"]
        metrics = outputs.get("metrics")
        contract = {
            "v": 1,
            "entry": entry["id"],
            "records": "{records.uri}",
            "outputs": {"bucket": "{outputs.bucket}", "base": f"edh-runs/{entry['id']}", "env": dict(outputs["env"]),
                        "local_dir": outputs.get("local_dir")},
            "collect_on_failure": list(outputs["collect_on_failure"]),
            "observe": {"progress": (outputs.get("progress") or {}).get("log_pattern"),
                        "metrics": None if not metrics else {"log_pattern": metrics.get("log_pattern"),
                                                             "file": metrics.get("file"),
                                                             "format": metrics.get("format"),
                                                             "result": metrics.get("result")}},
            "record_env": setting_env + [n for n in input_env if n not in setting_env],
            "entrypoint": list(entry["entrypoint"]["entrypoint"]) if entry["entrypoint"].get("entrypoint") else None,
            "log_sync_seconds": None,
            "sync_interval_seconds": names.duration_seconds(outputs["sync_interval"]) if outputs.get("sync_interval")
            else None,
            "upload_grace_seconds": grace_s,
            "max_runtime_s": max_s,
            "default_runtime_s": presets[entry["portal_preset"]]["max_runtime_s"],
            "startup_s": startup_s,
        }
        return {
            "runtime": {"max_runtime_s": max_s, "startup_s": startup_s, "upload_grace_s": grace_s,
                        "default_runtime_s": presets[entry["portal_preset"]]["max_runtime_s"]},
            "presets": presets,
            "portal_env": portal_env,
            "input_defaults": input_defaults,
            "env": {"settings": setting_env, "inputs": input_env, "outputs": sorted(outputs["env"]),
                    "constants": list(entry["order"]["constants"]),
                    "secrets": [entry["secrets"][k]["env"] for k in sorted(entry["secrets"])]},
            "adoption": sorted(adoption),
            "contract": contract,
        }

    def contract_size(self, contract: dict) -> int:
        """The compact JSON size of the contract once the deployment filled in its buckets (maximum lengths)."""
        filled = copy.deepcopy(contract)
        filled["records"] = "s3://" + "b" * 63 + "/v1"
        filled["outputs"]["bucket"] = "b" * 63
        filled["log_sync_seconds"] = 300
        return len(json.dumps(filled, separators=(",", ":")))


def _kinds_view(kinds: dict, entries: dict) -> dict:
    out = {}
    for kind, spec in sorted(kinds.items()):
        producers = sorted(eid for eid, e in entries.items() if any(p["kind"] == kind for p in e["compiled"]["produces"]))
        consumers = sorted(eid for eid, e in entries.items()
                           if any(kind in (i.get("kinds") or []) for i in e["compiled"]["inputs"].values()))
        out[kind] = {"attributes": list(spec.get("attributes") or []), "doc": spec.get("doc"),
                     "producers": producers, "consumers": consumers}
    return out


catalog_digest = canonical.catalog_digest


def _assemble(comp: _Compilation, base_digest: str | None, cli: str) -> dict | None:
    entries = {}
    for entry in comp.output_entries():
        if not entry.ok or entry.compiled is None:
            return None
        compiled = entry.compiled
        compiled["derived"] = comp.derive(compiled)
        size = comp.contract_size(compiled["derived"]["contract"])
        if size > names.CONTRACT_BUDGET_BYTES:
            comp.add_for(entry, "/outputs", "budget", f"the run contract is {size} bytes, above "
                                                      f"{names.CONTRACT_BUDGET_BYTES}: shorten the patterns")
            return None
        digest = canonical.digest(compiled)
        entries[entry.id] = {"version": compiled["version"], "digest": digest,
                             "marker": f"v1/{compiled['version']}/{canonical.short(digest)}",
                             "origin": entry.doc.layer, "extends": entry.doc.data.get("extends"),
                             "docs": entry.docs, "compiled": compiled}
    pipelines = {}
    compiled_entries = {eid: e["compiled"] for eid, e in entries.items()}
    kinds = comp.kinds
    for pid, doc in comp.pipelines.items():
        if pid in comp.disabled:
            continue
        if not comp.schema(doc, PIPELINE_SCHEMA):
            return None
        steps_entries = [s["entry"] for s in doc.data["steps"].values()]
        missing = [e for e in steps_entries if e in comp.disabled]
        if missing:
            if doc.layer == "builtin":
                continue  # a built-in pipeline over a disabled entry is not offered
            comp.add(doc, "pipelines", f"the pipeline uses disabled entries: {', '.join(missing)}", "/steps")
            return None
        compiled, issues = validate.check_pipeline(doc.data, compiled_entries, kinds)
        failed = False
        for pointer, rule, message, severity in issues:
            comp.add(doc, rule, message, pointer, severity)
            failed = failed or severity == "error"
        if failed:
            return None
        digest = canonical.digest(compiled)
        pipelines[pid] = {"version": doc.data["version"], "digest": digest, "origin": doc.layer,
                          "enabled_by_default": all(entries[e]["compiled"]["enabled_by_default"]
                                                    for e in steps_entries if e in entries),
                          "docs": {"title": doc.data["title"],
                                   "params": {k: v["help"] for k, v in (doc.data.get("params") or {}).items()
                                              if v.get("help")}},
                          "compiled": compiled}
    adoption: dict = {}
    for eid, e in sorted(entries.items()):
        for name in e["compiled"]["derived"]["adoption"]:
            adoption.setdefault(name, []).append(eid)
    sources = []
    for layer in comp.layers:
        docs = ([layer.head] if layer.head else []) + layer.entries + layer.pipelines
        sources += [{"path": d.rel, "sha256": d.sha256} for d in docs]
    sources += [{"path": path, "sha256": sha} for path, sha in comp.imports.items()]
    used_features = set()
    min_version = max([MIN_CLI_VERSION] + [FEATURE_VERSIONS[f] for f in used_features], key=version_tuple)
    lock = {
        "schema": LOCK_SCHEMA,
        "generated_by": f"pai {cli}",
        "min_cli_version": min_version,
        "catalog_digest": "",
        "base": None if base_digest is None else {"catalog_digest": base_digest,
                                                  "requires_base_digest": comp.requires_base},
        "sources": sorted(sources, key=lambda s: s["path"]),
        "images": dict(sorted(comp.images.items())),
        "scopes": dict(sorted(comp.scopes.items())),
        "kinds": _kinds_view(kinds, entries),
        "adoption_values": adoption,
        "disabled": sorted(comp.disabled),
        "entries": dict(sorted(entries.items())),
        "pipelines": dict(sorted(pipelines.items())),
    }
    lock["catalog_digest"] = catalog_digest(lock)
    return lock


def check_versions(lock: dict, previous: dict | None) -> list:
    """Findings for entries and pipelines whose digest changed without a higher version."""
    out = []
    if not previous:
        return out
    for section in ("entries", "pipelines"):
        old_items = previous.get(section) or {}
        for item_id, item in (lock.get(section) or {}).items():
            old = old_items.get(item_id)
            if not isinstance(old, dict):
                continue
            if item["version"] < old.get("version", 0):
                out.append(Finding(f"{section[:-1]} {item_id}", "version", f"version {item['version']} is lower than "
                                                                            f"the previous lock's {old['version']}"))
            elif item["digest"] != old.get("digest") and item["version"] <= old.get("version", 0):
                out.append(Finding(f"{section[:-1]} {item_id}", "version",
                                   f"{item_id} changed (digest {canonical.short(old.get('digest'))} -> "
                                   f"{canonical.short(item['digest'])}) but its version is still {item['version']}: "
                                   f"raise it to {old['version'] + 1}"))
    return out


def compile_catalog(builtin: Path | str | None = None, overlays=(), *, root: Path | str | None = None,
                    previous: dict | None = None, registry: Registry | None = None,
                    cli: str | None = None) -> CompileResult:
    """Compile the built-in catalog, plus overlays in order, into one lock. Never raises for catalog problems:
    they are findings, and ``lock`` is None when any finding is an error."""
    root = Path(root) if root is not None else repo_root()
    builtin = Path(builtin) if builtin is not None else builtin_dir(root)
    cli = cli or cli_version()
    findings: list = []
    try:
        registry = registry or Registry.from_dir(builtin / "schema")
    except SchemaError as exc:
        return CompileResult(None, [Finding(display_path(builtin / "schema", root), "schema", str(exc))])
    layers = [read_layer(builtin, layer="builtin", root=root, label="catalog")]
    labels = set()
    for index, directory in enumerate(overlays):
        label = Path(directory).name or f"overlay-{index + 1}"
        if label in labels:
            label = f"{label}-{index + 1}"
        labels.add(label)
        layers.append(read_layer(directory, layer="overlay", root=root, label=label))
    def has_errors(items) -> bool:
        return any(f.severity == "error" for f in items)

    def merge_findings(items) -> None:
        findings.extend([f for f in items if f not in findings])

    # The built-in catalog alone first: its digest is the base that overlays pin.
    base = _Compilation(layers[:1], root, registry)
    base.run()
    base_lock = None if has_errors(layers[0].findings + base.findings) else _assemble(base, None, cli)
    merge_findings(layers[0].findings + base.findings)
    if base_lock is None:
        for layer in layers[1:]:
            merge_findings(layer.findings)
        return CompileResult(None, findings)
    builtin_digest = base_lock["catalog_digest"]
    lock = base_lock
    if len(layers) > 1:
        for layer in layers[1:]:
            merge_findings(layer.findings)
            pinned = layer.head.data.get("requires_base_digest") if layer.head is not None else None
            if pinned and pinned != builtin_digest:
                findings.append(Finding(layer.head.rel, "overlays", f"the overlay requires the built-in catalog {pinned}, "
                                                                    f"but this checkout has {builtin_digest}",
                                        "/requires_base_digest", layer.head.line("/requires_base_digest")))
        effective = _Compilation(layers, root, registry)
        effective.run()
        merge_findings(effective.findings)
        lock = None if has_errors(findings) else _assemble(effective, builtin_digest, cli)
        merge_findings(effective.findings)
        if lock is None:
            return CompileResult(None, findings, builtin_digest)
    problems = registry.validate(lock, LOCK_SCHEMA_ID)
    for pointer, message in problems:
        findings.append(Finding("catalog.lock.json", "lock", f"internal error, the compiled lock breaks its schema: "
                                                             f"{message}", pointer))
    findings += check_versions(lock, previous)
    if [f for f in findings if f.severity == "error"]:
        return CompileResult(None, findings, builtin_digest)
    return CompileResult(lock, findings, builtin_digest)


# ----------------------------------------------------------------------------------------------- the lock file

def lock_text(lock: dict) -> str:
    return canonical.pretty(lock)


def comparable(lock: dict) -> dict:
    """The parts of a lock that ``--check`` compares (``generated_by`` names the CLI that wrote it, nothing else)."""
    return {k: v for k, v in lock.items() if k != "generated_by"}


def is_current(lock: dict, path: Path | str) -> bool:
    """Whether the file at ``path`` holds the same lock (ignoring ``generated_by``)."""
    try:
        existing = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(existing, dict) and comparable(existing) == comparable(lock)


def read_previous(path: Path | str) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == LOCK_SCHEMA else None


def write_lock(lock: dict, path: Path | str) -> Path:
    """Write the lock atomically (a temporary file in the same folder, then a rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = lock_text(lock)
    handle, temp = tempfile.mkstemp(prefix=".catalog-lock-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return path


def describe_findings(findings) -> str:
    return "\n".join(f.text() if f.severity == "error" else f"{f.text()} (warning)" for f in findings)
