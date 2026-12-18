"""``pai edh pipeline``: chains of catalog runs on AWS Batch (through EDH) and on this machine.

A pipeline is a small graph of catalog entries: a ``kind: Pipeline`` document in the catalog lock, or a pipeline
file (YAML or JSON) of the same shape. Each step names an entry, a preset, settings (``set``, which may use
``{params.<name>}``) and inputs (``{steps.<step>.outputs}``, ``{params.<name>}`` or an S3 URI). A step runs after
its ``after`` steps and after every step whose outputs it reads.

The planner checks the whole pipeline before anything is sent: known entries and presets, no cycles, at most 20
parents per step, input kinds that the producer entries declare, the ``require`` attributes of every binding
(from the producer step's settings), the entry rules, and the backends. It pre-assigns every step's run id, so a
consumer's input is the producer's deterministic prefix ``s3://<outputs-bucket>/edh-runs/<entry>/<run-id>/``
before the producer has even started, and it shows one plan with the expected cost and the cap.

Modes:

``batch-dependencies``
    Every step runs on AWS Batch. All steps are submitted at once, in topological order, each with EDH's
    ``job_dependencies`` on its parents' job ids. Nothing has to keep running on this machine: AWS Batch starts a
    step when its parents succeed and fails it when one fails.
``driver``
    A step runs on this machine (``backend: local``). The CLI submits each step when its parents have succeeded
    (a Batch step after Batch parents still goes in at once, with dependencies); a local step runs in the
    foreground. Without ``--watch`` it submits what is unblocked and exits; ``pipeline resume`` continues later.

Records: every pipeline run has an owner-only record ``<state dir>/pipelines/<pipeline-run-id>.json``
(``pai.edh.pipeline-run/v1``: per step the entry, run id, backend, job id, state, parents and earlier run ids), and
every step that starts gets its own run record ``<state dir>/runs/<run id>.json`` (``pai.edh.run/v1``, shared with
``pai edh runs``), whose run also carries ``pipeline`` and ``step`` in ``PAI_RUN_META``. The pipeline record is
written before each submission, so ``resume`` looks the pre-assigned run ids (the job names) up in EDH's listing
before it resubmits anything; it reloads the pipeline from the catalog or its file and refuses one that changed.

Never used: EDH Workflows or Applications, EDH's HPC job chains, a background process, a server that holds a
token. Every submission goes through EDH with the user's own token; EDH tags the owner; the CLI cancels only jobs
in the caller's own listing.

Exit codes: 0 when every step succeeded (or, without ``--watch``, when everything that could start was submitted),
10 (``run-failed``) with ``error.step`` and ``error.kind`` when a step failed, 130 on Ctrl-C (nothing is
cancelled), and the usual ``pai.edh/v1`` codes (2 usage, 3 auth, 4 not ready, 5 EDH error, 8 conflict).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

import click

from pai.edh import local_run as lr
from pai.edh import output
from pai.edh.credentials import redact, state_dir

API = "/api/containers/batch"
API_VERSION = "pai.edh/job-catalog-v1"
RECORD_SCHEMA = "pai.edh.pipeline-run/v1"
MODE_BATCH = "batch-dependencies"
MODE_DRIVER = "driver"
MAX_STEPS = 20
MAX_PARENTS = 20
POLL_SECONDS = 60          # EDH's job listing fans out over every queue and status: at most once a minute
LOST_LISTINGS = 3          # a job missing from this many listings over at least LOST_SECONDS is "lost"
LOST_SECONDS = 180
ENV_BUDGET_BYTES = 4096
MAX_LISTING_HOURS = 720
STEP_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
STEP_REF_RE = re.compile(r"^\{steps\.([a-z][a-z0-9-]{0,19})\.outputs\}$")
PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
PARAM_REF_RE = re.compile(r"\{params\.([a-z][a-z0-9_]{0,39})\}")
DERIVE_RE = re.compile(r"\{producer\.([a-z][a-z0-9_]{0,39})\.inputs\.([a-z][a-z0-9_]{0,39})\}")
PRUN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$")
DOC_KEYS = {"apiVersion", "kind", "id", "version", "title", "params", "steps"}
PARAM_KEYS = {"type", "default", "required", "min", "max", "choices", "help"}
PARAM_TYPES = ("string", "integer", "boolean", "s3-uri", "s3-prefix", "enum")
STEP_KEYS = {"entry", "preset", "backend", "set", "inputs", "after", "max_runtime"}
BACKENDS = ("auto", "batch", "eks", "local")

# Step states: the vocabulary of the pipeline-run record (pai.edh.pipeline-run/v1). "submitted" without a job id
# means the POST was sent but not confirmed: `resume` looks the run id up in EDH's listing before anything else.
PENDING = "pending"
IN_FLIGHT = frozenset({"submitted", "running"})
FAILED = frozenset({"failed", "timed-out", "cancelled", "lost", "skipped"})
DONE = frozenset({"succeeded"}) | FAILED
STATE_KINDS = {"timed-out": "timeout", "lost": "lost", "cancelled": "cancelled", "skipped": "dependency-failed"}
BATCH_WAITING = {"SUBMITTED": "submitted", "PENDING": "waiting for its dependencies", "RUNNABLE": "waiting for capacity",
                 "STARTING": "pulling the image"}
CANCEL_REASON = "Cancelled with pai edh pipeline"


# ----------------------------------------------------------------------------------------------- documents

@dataclass
class StepDef:
    name: str
    entry: str
    preset: str | None = None
    backend: str = "auto"
    set: dict = field(default_factory=dict)
    inputs: dict = field(default_factory=dict)
    after: list = field(default_factory=list)
    max_runtime: str | None = None


@dataclass
class PipelineDef:
    id: str
    version: int
    title: str
    params: dict
    steps: dict
    digest: str
    file: str | None
    doc: dict

    def view(self) -> dict:
        return {"id": self.id, "version": self.version, "title": self.title, "digest": self.digest, "file": self.file}


def _canonical(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _type_name(value: Any) -> str:
    return "a list" if isinstance(value, list) else "an object" if isinstance(value, dict) else type(value).__name__


def parse_pipeline(doc: Any, *, source: str, file: str | None = None) -> PipelineDef:
    """A pipeline document (``kind: Pipeline``) as a PipelineDef; unknown keys and wrong types fail (exit 2)."""
    problems = []

    def need(condition: bool, text: str) -> bool:
        if not condition:
            problems.append(text)
        return condition

    if not isinstance(doc, dict):
        raise lr.CatalogError(output.EXIT_USAGE, f"{source}: a pipeline document must be an object")
    for key in sorted(set(doc) - DOC_KEYS):
        problems.append(f"unknown key {key!r}")
    need(doc.get("apiVersion") == API_VERSION, f"apiVersion must be {API_VERSION}")
    need(doc.get("kind") == "Pipeline", "kind must be Pipeline")
    pid = doc.get("id")
    need(isinstance(pid, str) and bool(lr.ENTRY_ID_RE.match(pid)), "id must be 3 to 32 lowercase letters, digits and -")
    version = doc.get("version")
    need(isinstance(version, int) and not isinstance(version, bool) and version >= 1, "version must be an integer >= 1")
    title = doc.get("title")
    need(isinstance(title, str) and 0 < len(title) <= 80, "title must be a text of at most 80 characters")
    params = doc.get("params") or {}
    if need(isinstance(params, dict), "params must be an object"):
        for name, spec in params.items():
            where = f"params.{name}"
            if not need(isinstance(name, str) and bool(PARAM_NAME_RE.match(name)),
                        f"{where}: names are lowercase letters, digits and _"):
                continue
            if not need(isinstance(spec, dict), f"{where} must be an object"):
                continue
            for key in sorted(set(spec) - PARAM_KEYS):
                problems.append(f"{where}: unknown key {key!r}")
            need(spec.get("type") in PARAM_TYPES, f"{where}.type must be one of {', '.join(PARAM_TYPES)}")
            if spec.get("type") == "enum":
                need(isinstance(spec.get("choices"), list) and len(spec["choices"]) >= 1,
                     f"{where}: an enum needs choices")
    steps = doc.get("steps")
    parsed: dict = {}
    if need(isinstance(steps, dict) and 1 <= len(steps) <= MAX_STEPS,
            f"steps must be an object with 1 to {MAX_STEPS} steps"):
        for name, spec in steps.items():
            where = f"steps.{name}"
            if not need(isinstance(name, str) and bool(STEP_NAME_RE.match(name)),
                        f"{where}: step names are 1 to 20 lowercase letters, digits and -"):
                continue
            if not need(isinstance(spec, dict), f"{where} must be an object"):
                continue
            for key in sorted(set(spec) - STEP_KEYS):
                problems.append(f"{where}: unknown key {key!r}")
            entry = spec.get("entry")
            need(isinstance(entry, str) and bool(lr.ENTRY_ID_RE.match(entry)), f"{where}.entry must be an entry id")
            preset = spec.get("preset")
            need(preset is None or isinstance(preset, str), f"{where}.preset must be a text")
            backend = spec.get("backend", "auto")
            need(backend in BACKENDS, f"{where}.backend must be one of {', '.join(BACKENDS)}")
            sets = spec.get("set") or {}
            if need(isinstance(sets, dict), f"{where}.set must be an object"):
                for key, value in sets.items():
                    need(isinstance(value, (str, int, bool)) and not isinstance(value, float),
                         f"{where}.set.{key} must be a text, an integer or a boolean, not {_type_name(value)}")
            inputs = spec.get("inputs") or {}
            if need(isinstance(inputs, dict), f"{where}.inputs must be an object"):
                for key, value in inputs.items():
                    need(isinstance(value, str), f"{where}.inputs.{key} must be a text")
            after = spec.get("after") or []
            need(isinstance(after, list) and all(isinstance(a, str) for a in after) and len(after) <= MAX_PARENTS,
                 f"{where}.after must be a list of at most {MAX_PARENTS} step names")
            max_runtime = spec.get("max_runtime")
            need(max_runtime is None or (isinstance(max_runtime, str) and bool(lr.DURATION_RE.match(max_runtime))),
                 f"{where}.max_runtime must be a duration such as 90m or 4h")
            if isinstance(entry, str) and isinstance(sets, dict) and isinstance(inputs, dict) and isinstance(after, list):
                parsed[name] = StepDef(name=name, entry=entry, preset=preset, backend=backend, set=dict(sets),
                                       inputs=dict(inputs), after=list(after), max_runtime=max_runtime)
    if problems:
        raise lr.CatalogError(output.EXIT_USAGE, f"{source}: {problems[0]}" +
                              (f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""),
                              hint="\n".join(problems) if len(problems) > 1 else None)
    digest = "sha256:" + hashlib.sha256(_canonical(doc).encode("ascii")).hexdigest()
    # The record keeps the document in its own order (steps in file order break topological ties).
    return PipelineDef(id=pid, version=version, title=title, params=dict(params), steps=parsed, digest=digest,
                       file=file, doc=json.loads(json.dumps(doc)))


def _strict_yaml_loader():
    """A YAML loader with the YAML 1.2 core types only (no yes/no/on/off, octal, dates or floats) that refuses
    duplicate keys."""
    import yaml  # lazy: only pipeline files need PyYAML

    class Loader(yaml.SafeLoader):
        pass

    Loader.yaml_implicit_resolvers = {}
    Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
                                 list("tTfF"))
    Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^[-+]?[0-9]+$"), list("-+0123456789"))
    Loader.add_implicit_resolver("tag:yaml.org,2002:null", re.compile(r"^(?:~|null|Null|NULL|)$"),
                                 ["~", "n", "N", ""])

    def mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    return Loader, yaml


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_pipeline_file(path: Path) -> PipelineDef:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise lr.CatalogError(output.EXIT_USAGE, f"cannot read {path}: {exc.strerror}") from None
    if path.suffix == ".json":
        try:
            doc = json.loads(text, object_pairs_hook=_no_duplicates)
        except ValueError as exc:
            raise lr.CatalogError(output.EXIT_USAGE, f"{path} is not valid JSON: {exc}") from None
    else:
        try:
            loader, yaml = _strict_yaml_loader()
        except ImportError:
            raise lr.CatalogError(output.EXIT_USAGE, f"{path}: reading YAML needs PyYAML (pip install pyyaml), or "
                                                     "write the pipeline as JSON") from None
        try:
            doc = yaml.load(text, Loader=loader)  # noqa: S506 - a SafeLoader subclass with fewer types
        except yaml.YAMLError as exc:
            raise lr.CatalogError(output.EXIT_USAGE, f"{path} is not valid YAML: {exc}") from None
    return parse_pipeline(doc, source=str(path), file=str(path.resolve()))  # resume works from any directory


def _in_order(items: Mapping, order: Any) -> dict:
    if not isinstance(order, list):
        return dict(items)
    ordered = {key: items[key] for key in order if key in items}
    ordered.update({key: value for key, value in items.items() if key not in ordered})
    return ordered


def compiled_pipeline_doc(pipeline_id: str, record: Mapping) -> dict:
    """A pipeline of the lock as a pipeline document: the compiler keeps the source order of the steps and
    parameters in ``order`` (the lock's keys are sorted) and the title in ``docs``."""
    compiled = record.get("compiled") if isinstance(record.get("compiled"), dict) else record
    docs = record.get("docs") if isinstance(record.get("docs"), dict) else {}
    doc = {key: value for key, value in compiled.items() if key not in ("order", "docs", "enabled_by_default")}
    order = compiled.get("order") if isinstance(compiled.get("order"), dict) else {}
    if isinstance(doc.get("steps"), dict):
        doc["steps"] = _in_order(doc["steps"], order.get("steps"))
    if isinstance(doc.get("params"), dict):
        doc["params"] = _in_order(doc["params"], order.get("params"))
    doc.setdefault("apiVersion", API_VERSION)
    doc.setdefault("kind", "Pipeline")
    doc.setdefault("id", pipeline_id)
    doc.setdefault("version", record.get("version") or 1)
    doc.setdefault("title", docs.get("title") or compiled.get("title") or pipeline_id)
    return {"apiVersion": doc.pop("apiVersion"), "kind": doc.pop("kind"), **doc}


def load_pipeline(ref: str, lock: Mapping) -> PipelineDef:
    """A pipeline of the lock by id, or a pipeline file (a path, or a name ending in .yaml, .yml or .json)."""
    path = Path(ref).expanduser()
    if path.is_file() or ref.endswith((".yaml", ".yml", ".json")):
        if not path.is_file():
            raise lr.CatalogError(output.EXIT_USAGE, f"pipeline file {ref} does not exist")
        return load_pipeline_file(path)
    pipelines = lock.get("pipelines") or {}
    record = pipelines.get(ref) if isinstance(pipelines, dict) else None
    if not isinstance(record, dict):
        known = sorted(pipelines) if isinstance(pipelines, dict) else []
        close = __import__("difflib").get_close_matches(ref, known, n=1)
        raise lr.CatalogError(output.EXIT_USAGE, f"unknown pipeline {ref!r}",
                              hint=(f"Did you mean {close[0]}? " if close else "") +
                                   f"Pipelines: {', '.join(known) or 'none'}; or pass a pipeline file.")
    doc = compiled_pipeline_doc(ref, record)
    pdef = parse_pipeline(doc, source=f"pipeline {ref}")
    if record.get("digest"):
        pdef.digest = str(record["digest"])
    return pdef


# ----------------------------------------------------------------------------------------------- graph

def step_parents(pdef: PipelineDef) -> tuple:
    """(parents per step, data producers per step: {input key: producer step})."""
    parents, data = {}, {}
    for name, step in pdef.steps.items():
        refs = {}
        for key, value in step.inputs.items():
            match = STEP_REF_RE.match(value.strip())
            if match:
                refs[key] = match.group(1)
        ordered = []
        for parent in list(step.after) + list(refs.values()):
            if parent not in ordered:
                ordered.append(parent)
        parents[name], data[name] = ordered, refs
    return parents, data


def topological(pdef: PipelineDef | None, parents: Mapping, names: list | None = None) -> list:
    """The steps in dependency order (file order among equals); a cycle fails with its members (exit 2)."""
    names = list(pdef.steps) if names is None else list(names)
    remaining = {name: set(parents[name]) for name in names}
    order = []
    while remaining:
        ready = [name for name in names if name in remaining and not remaining[name]]
        if not ready:
            raise lr.CatalogError(output.EXIT_USAGE, f"pipeline {pdef.id if pdef else ''} has a cycle through "
                                                     f"{', '.join(sorted(remaining))}")
        for name in ready:
            order.append(name)
            del remaining[name]
            for others in remaining.values():
                others.discard(name)
    return order


def check_pipeline(pdef: PipelineDef, lock: Mapping, *, max_parents: int = MAX_PARENTS) -> tuple:
    """Static checks against the lock: entries, presets, settings, inputs, references, kinds, parents, cycles.
    Returns (order, parents, data producers)."""
    parents, data = step_parents(pdef)
    problems = []
    for name, step in pdef.steps.items():
        where = f"steps.{name}"
        for parent in step.after:
            if parent not in pdef.steps:
                problems.append(f"{where}.after: unknown step {parent!r}")
            elif parent == name:
                problems.append(f"{where}.after: a step cannot run after itself")
        if len(parents[name]) > max_parents:
            problems.append(f"{where} has {len(parents[name])} parents; at most {max_parents}")
        try:
            entry = lr.find_entry(lock, step.entry)
        except lr.CatalogError as err:
            problems.append(f"{where}: {err.message}")
            continue
        if step.preset is not None and step.preset not in entry.presets:
            problems.append(f"{where}: {entry.id} has no preset {step.preset!r} "
                            f"(presets: {', '.join(entry.presets)})")
        for key, value in step.set.items():
            if key not in entry.settings:
                problems.append(f"{where}.set: {entry.id} has no setting {key!r}")
            for param in PARAM_REF_RE.findall(str(value)):
                if param not in pdef.params:
                    problems.append(f"{where}.set.{key}: unknown parameter {param!r}")
        for key, value in step.inputs.items():
            spec = entry.inputs.get(key)
            if not isinstance(spec, dict):
                problems.append(f"{where}.inputs: {entry.id} has no input {key!r}")
                continue
            text = value.strip()
            match = STEP_REF_RE.match(text)
            params = PARAM_REF_RE.fullmatch(text)
            if match:
                producer_name = match.group(1)
                if producer_name not in pdef.steps:
                    problems.append(f"{where}.inputs.{key}: unknown step {producer_name!r}")
                    continue
                if producer_name == name:
                    problems.append(f"{where}.inputs.{key}: a step cannot read its own outputs")
                    continue
                try:
                    producer = lr.find_entry(lock, pdef.steps[producer_name].entry)
                except lr.CatalogError:
                    continue
                kinds = [str(k) for k in spec.get("kinds") or []]
                if kinds and not set(kinds) & set(producer.produced_kinds):
                    problems.append(f"{where}.inputs.{key} expects {' or '.join(kinds)}; {producer.id} (step "
                                    f"{producer_name}) produces {', '.join(producer.produced_kinds) or 'nothing'}")
            elif params:
                if params.group(1) not in pdef.params:
                    problems.append(f"{where}.inputs.{key}: unknown parameter {params.group(1)!r}")
            elif not text.startswith("s3://"):
                problems.append(f"{where}.inputs.{key}: use {{steps.<step>.outputs}}, {{params.<name>}} or an S3 URI")
    if problems:
        raise lr.CatalogError(output.EXIT_USAGE, f"pipeline {pdef.id}: {problems[0]}" +
                              (f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""),
                              hint="\n".join(problems) if len(problems) > 1 else None)
    return topological(pdef, parents), parents, data


def resolve_params(pdef: PipelineDef, pairs) -> dict:
    """Parameter values: defaults, then ``--set NAME=VALUE`` (typed; exit 2 for unknown or missing ones)."""
    given = lr.parse_set_pairs(pairs, "--set")
    unknown = sorted(set(given) - set(pdef.params))
    if unknown:
        raise lr.CatalogError(output.EXIT_USAGE, f"pipeline {pdef.id} has no parameter {unknown[0]!r}",
                              hint=f"Parameters: {', '.join(pdef.params) or 'none'}")
    values, missing = {}, []
    for name, spec in pdef.params.items():
        raw = given.get(name, spec.get("default"))
        if raw is None or raw == "":
            if spec.get("required"):
                missing.append(name)
            continue
        values[name] = _param_value(pdef, name, spec, raw)
    if missing:
        raise lr.CatalogError(output.EXIT_USAGE, f"pipeline {pdef.id} needs "
                                                 + ", ".join(f"--set {m}=<value>" for m in missing))
    return values


def _param_value(pdef: PipelineDef, name: str, spec: Mapping, raw: Any) -> Any:
    kind = spec.get("type")
    flag = f"--set {name}"
    if kind == "integer":
        if isinstance(raw, bool) or not re.match(r"^-?[0-9]+$", str(raw).strip()):
            raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: expected an integer, got {raw!r}")
        value = int(str(raw).strip())
        if spec.get("min") is not None and value < int(spec["min"]):
            raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: must be at least {spec['min']}")
        if spec.get("max") is not None and value > int(spec["max"]):
            raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: must be at most {spec['max']}")
        return value
    if kind == "boolean":
        value = lr._bool_value(raw)
        if value is None:
            raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: expected true or false")
        return value
    text = str(raw)
    if kind == "enum" and text not in [str(c) for c in spec.get("choices") or []]:
        raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: must be one of {', '.join(map(str, spec['choices']))}")
    if kind in ("s3-uri", "s3-prefix"):
        match = lr.S3_RE.match(text)
        if not match or (kind == "s3-prefix" and not text.endswith("/")):
            raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: expected an S3 {'prefix ending in /' if kind == 's3-prefix' else 'URI'}")
    if "\n" in text or lr._secret_like(text):
        raise lr.CatalogError(output.EXIT_USAGE, f"{flag}: the value must be one line and must not look like a secret")
    return text


def _substitute(value: Any, params: Mapping, where: str) -> Any:
    """``{params.<name>}`` in a step value: a whole-value reference keeps the parameter's type; an unset optional
    parameter drops the value (None)."""
    if not isinstance(value, str):
        return value
    whole = PARAM_REF_RE.fullmatch(value.strip())
    if whole:
        return params.get(whole.group(1))

    def one(match):
        if match.group(1) not in params:
            raise lr.CatalogError(output.EXIT_USAGE, f"{where}: parameter {match.group(1)} has no value")
        return str(params[match.group(1)])

    return PARAM_REF_RE.sub(one, value)


# ----------------------------------------------------------------------------------------------- AWS Batch

def batch_state(job: Mapping) -> tuple:
    """(step state, error kind, detail, exit code) of an EDH-listed Batch job."""
    status = str(job.get("status") or "")
    reason = str(job.get("statusReason") or "")
    container = job.get("container") or {}
    attempts = job.get("attempts") or []
    last = (attempts[-1].get("container") or {}) if attempts and isinstance(attempts[-1], dict) else {}
    code = container.get("exitCode", last.get("exitCode"))
    container_reason = str(container.get("reason") or last.get("reason") or "")
    if status in BATCH_WAITING:
        return "submitted", None, BATCH_WAITING[status], None
    if status == "RUNNING":
        return "running", None, "running", None
    if status == "SUCCEEDED":
        return "succeeded", None, "exit 0", code
    text = f"{reason} {container_reason}"
    if "Dependent Job failed" in text or "dependent job" in text.lower():
        kind = "dependency-failed"
    elif reason.startswith(CANCEL_REASON) or "Cancelled with pai edh" in reason or "Terminated by user" in reason:
        kind = "cancelled"
    elif "MISCONFIGURATION" in text:
        kind = "unschedulable"
    elif code == 124 or "attempt duration exceeded timeout" in text.lower():
        kind = "timeout"
    elif code == 64:
        kind = "run-id-conflict"
    elif "OutOfMemoryError" in text or code == 137:
        kind = "oom"
    elif "CannotPullContainerError" in text:
        kind = "image-pull"
    elif "Host EC2" in text:
        kind = "host-terminated"
    else:
        kind = "exit-code"
    state = "cancelled" if kind == "cancelled" else "timed-out" if kind == "timeout" else "failed"
    detail = reason or container_reason or (f"exit {code}" if code is not None else "failed")
    return state, kind, detail, code


class BatchSteps:
    """The Batch side of a pipeline: EDH's listings (read once per command), forms, submits, cancels."""

    def __init__(self, ctx: click.Context, out: lr.Out):
        self.ctx = ctx
        self.out = out
        self._session = None
        self._definitions = None
        self._queues = None
        self._prices: dict = {}

    def session(self) -> tuple:
        if self._session is None:
            from pai.edh import cmd_batch

            self._session = cmd_batch._session(self.ctx)
        return self._session

    @property
    def settings(self):
        return self.session()[0]

    @property
    def client(self):
        return self.session()[1]

    def user(self) -> str | None:
        from pai.edh import cmd_batch

        settings, client = self.session()
        return cmd_batch._user(settings, client)

    def definitions(self) -> list:
        if self._definitions is None:
            from pai.edh import cmd_batch

            self._definitions = cmd_batch.visible_definitions(self.client)
        return self._definitions

    def queues(self) -> list:
        if self._queues is None:
            from pai.edh import cmd_batch

            self._queues = cmd_batch.visible_queues(self.client)
        return self._queues

    def readiness(self, entry: lr.Entry) -> dict:
        """``state`` (ready, ready (drift), ready (legacy), not-deployed, not-visible, needs-contract) with the
        definition, its queue and the reason."""
        from pai.edh import cmd_batch

        if entry.backend("batch") is None:
            return {"state": "—", "reason": f"{entry.id} declares no AWS Batch backend"}
        definition = lr.pick_definition(self.definitions(), entry.id,
                                        cmd_batch._batch_setting(self.settings, "name_prefix"))
        if definition is None:
            return {"state": "not-deployed",
                    "reason": f"{entry.id} has no visible definition. The PAI admin deploys it: add it to "
                              "catalog_enabled (if it is off by default), lock its image (pai edh admin catalog "
                              "images --build --write-lock), then terraform -chdir=edh-on-aws/infra apply. Docs: "
                              "edh-on-aws/docs/training-jobs.md#deploy-an-entry"}
        name, revision = definition.get("jobDefinitionName"), definition.get("revision")
        arn = str(definition.get("jobDefinitionArn") or "")
        image = lr.definition_image(definition) or ""
        if (not arn.endswith(f":job-definition/{name}:{revision}") or definition.get("type") != "container"
                or "@sha256:" not in image or not (definition.get("timeout") or {}).get("attemptDurationSeconds")):
            return {"state": "not-deployed", "definition": definition,
                    "reason": f"{name}:{revision} is not a catalog definition (it needs a revision ARN, a container "
                              "type, an image digest and a timeout)"}
        queue_name = lr.definition_tags(definition).get("pai:queue")
        queue = next((q for q in self.queues() if q.get("jobQueueName") == queue_name), None)
        if queue is None:
            return {"state": "not-visible", "definition": definition,
                    "reason": f"the queue {queue_name or '(none)'} of {name} is not visible to this EDH cluster, or "
                              "it is disabled"}
        try:
            cmd_batch.check_compatible(queue, definition)
        except cmd_batch.BatchFailure as failure:
            return {"state": "not-visible", "definition": definition, "reason": failure.message}
        contract = lr.definition_contract(definition)
        if contract is None and entry.image.get("requires_contract"):
            return {"state": "needs-contract", "definition": definition,
                    "reason": f"{entry.id} needs the run contract on Batch, and the deployed image has none: the PAI "
                              "admin runs pai edh admin catalog images --build --write-lock, then applies."}
        deployed = lr.definition_env(definition).get("PAI_CATALOG")
        state = "ready"
        if contract is None and entry.image.get("contract", "v1") == "v1":
            state = "ready (legacy)"
        elif deployed and deployed != entry.marker:
            state = "ready (drift)"
        return {"state": state, "definition": definition, "queue": queue, "contract": contract,
                "reason": f"{name}:{revision} on {queue_name}", "deployed_marker": deployed}

    def outputs_bucket(self, definition: Mapping | None) -> str | None:
        return lr.outputs_bucket(definition, self.definitions(), self.settings)

    def form(self, request: lr.RunRequest, ready: Mapping, *, dependencies: list, bucket: str | None) -> dict:
        """The exact EDH form of one step (``POST /api/containers/batch/job``)."""
        from pai.edh import cmd_batch

        definition = ready["definition"]
        env = request.run_env()
        if ready.get("contract") is None:
            env += legacy_outputs(request, bucket)
        for name, value in env:
            if cmd_batch._SECRET_VALUE.search(str(value)):
                raise lr.CatalogError(output.EXIT_USAGE, f"refusing to send {name}: the value looks like a secret")
        env_vars = json.dumps([{"name": n, "value": v} for n, v in env], separators=(",", ":"))
        if len(env_vars.encode("utf-8")) > ENV_BUDGET_BYTES:
            raise lr.CatalogError(output.EXIT_USAGE, f"the environment of {request.run_id} is "
                                                     f"{len(env_vars.encode('utf-8'))} bytes; at most "
                                                     f"{ENV_BUDGET_BYTES}")
        form = {"job_name": request.run_id, "job_definition": definition["jobDefinitionArn"],
                "job_queue": ready["queue"]["jobQueueName"], "execution_timeout": str(request.max_runtime_s),
                "envVars": env_vars}
        if dependencies:
            if len(dependencies) > MAX_PARENTS:
                raise lr.CatalogError(output.EXIT_USAGE, f"{request.run_id} depends on {len(dependencies)} jobs; at "
                                                         f"most {MAX_PARENTS}")
            form["job_dependencies"] = ",".join(dependencies)
        forbidden = cmd_batch.NEVER_SENT | {"overrideCommands", "array_size", "consumableResources"}
        if forbidden & set(form):  # defence in depth
            raise lr.CatalogError(output.EXIT_USAGE, f"refusing to send {sorted(forbidden & set(form))}")
        return form

    def submit(self, form: Mapping) -> str:
        """POST once (never retried); after a lost reply the job is looked up by its name."""
        from pai.edh import cmd_batch

        name, queue = form["job_name"], form["job_queue"]
        try:
            reply = self.client.request("POST", f"{API}/job", form=dict(form))
        except Exception as exc:  # noqa: BLE001 - mapped below
            failure = cmd_batch._edh_failure(exc)
            if failure is None:
                raise
            if failure.exit_code in (output.EXIT_TIMEOUT, output.EXIT_TRANSPORT):
                found = self.find_by_name(name, 3600, queue)
                if found:
                    self.out.warn(f"EDH's reply was lost ({failure.message}); found the submitted job by its name")
                    return found
                raise lr.CatalogError(failure.exit_code, failure.message,
                                      "The job may still have been submitted: `pai edh pipeline resume` looks it up "
                                      "by its name before it submits anything.", stage="submit") from None
            hint = failure.hint
            if failure.exit_code == output.EXIT_EDH_ERROR and "submit" in failure.message.lower():
                hint = ("AWS Batch refused the job. Usual cause: the PAI submit policy is not attached to EDH's "
                        "controller role yet; whoever did the one-time setup attaches it once (step OP-I2, pai edh "
                        "admin bundle render). Check: pai edh doctor --aws.")
            raise lr.CatalogError(failure.exit_code, failure.message, hint, stage="submit") from None
        text = reply if isinstance(reply, str) else json.dumps(reply, default=str)
        match = cmd_batch._SUBMITTED.search(text)
        job_id = match.group(1) if match else self.find_by_name(name, 3600, queue)
        if not job_id:
            raise lr.CatalogError(output.EXIT_EDH_ERROR, f"{name} was submitted but EDH returned no job id",
                                  "`pai edh pipeline resume` finds it by its name.", stage="submit")
        return job_id

    def jobs(self, since_seconds: float) -> list:
        from pai.edh import cmd_batch

        seconds = min(max(int(since_seconds), 3600), MAX_LISTING_HOURS * 3600)
        return cmd_batch.own_jobs(self.client, seconds)

    def find_by_name(self, name: str, since_seconds: float, queue: str | None = None) -> str | None:
        from pai.edh import cmd_batch

        try:
            jobs = cmd_batch.own_jobs(self.client, int(since_seconds), queue=queue)
        except Exception:  # noqa: BLE001 - the lookup is best effort
            return None
        found = sorted((j for j in jobs if j.get("jobName") == name), key=lambda j: j.get("createdAt") or 0)
        return found[-1].get("jobId") if found else None

    def cancel(self, job_id: str, reason: str) -> None:
        from pai.edh import cmd_batch

        try:
            self.client.request("DELETE", f"{API}/job", form={"job_id": job_id, "reason": reason})
        except Exception as exc:  # noqa: BLE001
            failure = cmd_batch._edh_failure(exc)
            if failure is None:
                raise
            raise lr.CatalogError(failure.exit_code, failure.message, failure.hint, stage="cancel") from None

    def price(self, entry: lr.Entry, ready: Mapping, preset: str, max_runtime_s: int) -> dict:
        """Hourly price (AWS Price List, else EDH's pricing), the expected cost and the cap of one step."""
        from pai.edh import cmd_batch, pricing

        definition = ready.get("definition") or {}
        instance_type = lr.definition_tags(definition).get("pai:instance-type")
        region = cmd_batch._arn_region(definition.get("jobDefinitionArn")) or getattr(self.settings, "region", None)
        quote = None
        if instance_type and region:
            key = (instance_type, region)
            if key not in self._prices:
                reasons: list = []
                self._prices[key] = pricing.quote(instance_type, region, self.settings,
                                                  session=cmd_batch.aws_session(self.settings, region),
                                                  client=self.client, reasons=reasons)
                if self._prices[key] is None:
                    self.out.warn(pricing.unknown_warning(instance_type, reasons))
            quote = self._prices[key]
        attempts = int((definition.get("retryStrategy") or {}).get("attempts") or 1)
        expected = ((entry.presets.get(preset) or {}).get("expected") or {})
        expected_s = lr.duration_seconds(expected["duration"]) if expected.get("duration") else None
        startup = entry.startup_s
        hourly = quote.usd if quote is not None else None
        return {"hourly": hourly, "currency": "USD", "source": quote.source if quote is not None else "unknown",
                "instance_type": instance_type, "attempts": attempts,
                "expected": round((expected_s + startup) / 3600 * hourly, 2) if hourly and expected_s else None,
                "expected_source": expected.get("source"),
                "cap": round(attempts * (max_runtime_s + startup) / 3600 * hourly, 2) if hourly else None}


def legacy_outputs(request: lr.RunRequest, bucket: str | None) -> list:
    """The output variables the CLI renders for a deployed image without the run contract (legacy mode)."""
    templates = request.entry.outputs.get("env") or {}
    if not templates:
        return []
    if not bucket:
        raise lr.CatalogError(output.EXIT_NOT_FOUND, f"the deployed {request.entry.id} has no run contract, and no "
                                                     "outputs bucket is known for its outputs",
                              hint="Set edh.runs.outputsBucket (pai edh init writes it), or ask the PAI admin to layer "
                                   "the image: pai edh admin catalog images --build --write-lock, then apply.")
    prefix = f"edh-runs/{request.entry.id}/{request.run_id}"
    values = {"outputs.bucket": bucket, "outputs.prefix": prefix, "outputs.uri": f"s3://{bucket}/{prefix}",
              "run.id": request.run_id}
    return [(name, re.sub(r"\{(outputs\.bucket|outputs\.prefix|outputs\.uri|run\.id)\}",
                          lambda m: values[m.group(1)], str(template)))
            for name, template in templates.items()]


# ----------------------------------------------------------------------------------------------- records

def pipelines_dir() -> Path:
    return state_dir() / "pipelines"


def record_path(prun_id: str) -> Path:
    if not PRUN_RE.match(prun_id or ""):
        raise lr.CatalogError(output.EXIT_USAGE, f"{prun_id!r} is not a pipeline run id")
    return pipelines_dir() / f"{prun_id}.json"


def new_prun_id(pipeline_id: str, now: datetime) -> str:
    base = pipeline_id[:32]
    for _ in range(64):
        prun = f"{base}-{now.strftime('%y%m%d')}-{now.strftime('%H%M%S')}-{secrets.token_hex(2)}"
        if not (pipelines_dir() / f"{prun}.json").exists():
            return prun
    raise lr.CatalogError(output.EXIT_CONFLICT, f"cannot find a free pipeline run id for {pipeline_id}")


def find_record(ref: str) -> dict:
    """A pipeline run by id, unique prefix, or ``@last`` (the newest on this machine)."""
    folder = pipelines_dir()
    try:
        names = sorted(p.stem for p in folder.glob("*.json") if PRUN_RE.match(p.stem))
    except OSError:
        names = []
    if ref == "@last":
        if not names:
            raise lr.CatalogError(output.EXIT_NOT_FOUND, "no pipeline run on this machine yet")
        records = [lr.read_private_json(folder / f"{n}.json") for n in names]
        return max(records, key=lambda r: str(r.get("created_at") or ""))
    if ref in names:
        return lr.read_private_json(folder / f"{ref}.json")
    matches = [n for n in names if n.startswith(ref)]
    if len(matches) == 1:
        return lr.read_private_json(folder / f"{matches[0]}.json")
    if len(matches) > 1:
        raise lr.CatalogError(output.EXIT_USAGE, f"{ref!r} matches several pipeline runs: {', '.join(matches[:5])}")
    raise lr.CatalogError(output.EXIT_NOT_FOUND, f"no pipeline run {ref!r} on this machine",
                          hint="Pipeline runs are recorded on the machine that started them: pai edh pipeline list")


def save_record(record: dict, now: datetime) -> None:
    record["updated_at"] = lr.iso(now)
    lr.write_private_json(record_path(record["prun_id"]), record)


@contextlib.contextmanager
def record_lock(prun_id: str, *, wait: bool = False):
    """An advisory lock on one pipeline run, so that two commands never drive it at the same time.

    Yields True when this process holds the lock. ``run``, ``resume`` and ``cancel`` refuse a busy run (exit 8);
    ``status`` then shows the states without writing them.
    """
    try:
        import fcntl
    except ImportError:  # no POSIX advisory locks here: nothing to coordinate with
        yield True
        return
    folder = lr.ensure_private_dir(pipelines_dir())
    fd = os.open(folder / f"{record_path(prun_id).stem}.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            held = True
        except OSError:
            held = False
        yield held
        if held:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _busy(prun_id: str) -> lr.CatalogError:
    return lr.CatalogError(output.EXIT_CONFLICT, f"another pai edh command is working on pipeline run {prun_id}",
                           hint="Wait for it to finish (or stop it), then try again.")


def record_graph(record: Mapping) -> tuple:
    """(order, parents) of a pipeline run, from its own record (its steps' ``after`` lists)."""
    steps = record.get("steps") or {}
    parents = {name: [p for p in (step.get("after") or []) if p in steps] for name, step in steps.items()}
    return topological(None, parents, list(steps)), parents


def overall_state(record: Mapping) -> str:
    states = [s.get("state") for s in (record.get("steps") or {}).values()]
    if states and all(s == "succeeded" for s in states):
        return "succeeded"
    if any(s in IN_FLIGHT for s in states):
        return "running"
    if any(s in FAILED for s in states):
        return "cancelled" if all(s in ("cancelled", "succeeded") for s in states) else "failed"
    return "incomplete"


def run_record_of(run_id: str | None) -> dict | None:
    """The owner-only run record of a step's run on this machine (``<state dir>/runs/<run id>.json``), or None."""
    if not run_id or not lr.RUN_ID_RE.match(run_id) or not lr.local_run_exists(run_id):
        return None
    try:
        return lr.read_private_json(lr.local_record_path(run_id))
    except lr.CatalogError:
        return None


def local_status_of(record: Mapping | None) -> dict | None:
    folder = ((record or {}).get("outputs") or {}).get("local_dir")
    if not folder:
        return None
    try:
        data = json.loads((Path(str(folder)) / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _table(rows: list, columns: list) -> list:
    cells = [[("" if r.get(k) is None else str(r.get(k))) for k, _ in columns] for r in rows]
    widths = [max([len(title)] + [len(c[i]) for c in cells]) for i, (_, title) in enumerate(columns)]
    lines = ["  ".join(title.ljust(widths[i]) for i, (_, title) in enumerate(columns)).rstrip()]
    lines += ["  ".join(c[i].ljust(widths[i]) for i in range(len(columns))).rstrip() for c in cells]
    return lines


def _money(value: Any) -> str:
    return "?" if value is None else f"${value:.2f}"


# ----------------------------------------------------------------------------------------------- the engine

@dataclass
class Resolved:
    """What a step's run is made of: values, inputs and where its outputs go (no network beyond the cached
    readiness reads)."""

    entry: lr.Entry
    preset: str
    values: dict
    max_runtime_s: int
    preset_s: int
    ready: dict | None
    definition: dict | None
    bucket: str | None
    bindings: dict


@dataclass
class StepPlan:
    name: str
    entry: lr.Entry
    backend: str
    request: lr.RunRequest
    ready: dict | None = None
    bucket: str | None = None
    form: dict | None = None
    local: Any = None
    price: dict | None = None


class Engine:
    """Plans, submits and follows the steps of one pipeline run.

    The pipeline record (``pai.edh.pipeline-run/v1``) is the source of truth for the steps' run ids, job ids and
    states; what each step's run is made of lives in its own run record (``pai.edh.run/v1``), and a step that has
    not started is rendered again from the pipeline document. ``pdef`` is needed only to start steps (``run``,
    ``resume``); ``status`` and ``cancel`` work from the record alone.
    """

    def __init__(self, ctx: click.Context, out: lr.Out, record: dict, lock: Mapping, *,
                 pdef: PipelineDef | None = None, watch: bool = False, local_options: lr.LocalOptions | None = None):
        self.ctx = ctx
        self.obj = ctx.find_object(dict) or {}
        self.out = out
        self.record = record
        self.lock = lock
        self.pdef = pdef
        self.order, self.parents = record_graph(record)
        self.data = step_parents(pdef)[1] if pdef is not None else {}
        self.watch = watch
        self.batch = BatchSteps(ctx, out)
        self.machine = lr.Machine.from_obj(self.obj)
        self.local_options = local_options or lr.LocalOptions()
        self.sleep = self.obj.get("sleep") or time.sleep
        self.last_listing: datetime | None = None
        self.listed: dict = {}     # job id -> job, from the caller's own EDH listing (owner-filtered by EDH)
        self.misses: dict = {}
        self.details: dict = {}    # step -> {"kind", "detail", "reason", "exit_code"}: shown, never stored
        self.memo: dict = {}
        self.listing_failures = 0
        self.git = lr.git_state(lr.repo_root(), self.machine.runner, self.machine.which)

    # -- time, persistence, output -----------------------------------------------------------------------------

    def now(self) -> datetime:
        return lr.utcnow(self.obj)

    def save(self) -> None:
        save_record(self.record, self.now())

    def step(self, name: str) -> dict:
        return self.record["steps"][name]

    def note(self, name: str, **details) -> None:
        self.details.setdefault(name, {}).update(details)

    def kind_of(self, name: str) -> str | None:
        return (self.details.get(name) or {}).get("kind") or STATE_KINDS.get(self.step(name).get("state"))

    def event(self, name: str) -> None:
        step, detail = self.step(name), self.details.get(name) or {}
        if self.out.as_json and self.watch:
            self.out.event({"type": "status", "prun_id": self.record["prun_id"], "step": name,
                            "run_id": step.get("run_id"), "job_id": step.get("job_id"), "state": step.get("state"),
                            "kind": self.kind_of(name), "detail": detail.get("detail"), "time": lr.iso(self.now())})
        elif not self.out.as_json:
            text = detail.get("detail") or detail.get("reason") or ""
            self.out.info(f"{self.now().strftime('%H:%M:%S')} {name:<12} {str(step.get('state')).upper():<10} {text}")

    def user(self) -> str | None:
        try:
            return self.batch.user()
        except Exception as exc:  # noqa: BLE001 - only the claimed user of PAI_RUN_META
            if lr.as_catalog_error(exc) is None:
                raise
            return getattr(self.obj.get("settings"), "user", None)

    def view(self) -> dict:
        steps = []
        for name in self.order:
            step = self.step(name)
            record = run_record_of(step.get("run_id"))
            outputs = (record or {}).get("outputs") or {}
            detail = dict(self.details.get(name) or {})
            if step.get("backend") == "local" and record is not None and "kind" not in detail:
                status = local_status_of(record) or {}
                detail.update({k: status.get(k) for k in ("kind", "reason", "exit_code") if status.get(k) is not None})
            steps.append({"step": name, "entry": step.get("entry"), "backend": step.get("backend"),
                          "run_id": step.get("run_id"), "job_id": step.get("job_id"), "state": step.get("state"),
                          "kind": detail.get("kind") or STATE_KINDS.get(step.get("state")),
                          "detail": detail.get("detail") or detail.get("reason"), "exit_code": detail.get("exit_code"),
                          "after": list(step.get("after") or []), "previous_run_ids": list(
                              step.get("previous_run_ids") or []),
                          "outputs": outputs.get("uri") or outputs.get("local_dir"),
                          "submitted_at": (record or {}).get("submitted_at") or (record or {}).get("created_at")})
        record = self.record
        return {"prun_id": record.get("prun_id"), "pipeline": record.get("pipeline"), "mode": record.get("mode"),
                "params": record.get("params"), "state": overall_state(record), "steps": steps,
                "created_at": record.get("created_at"), "updated_at": record.get("updated_at")}

    # -- rendering -------------------------------------------------------------------------------------------

    def entry(self, name: str) -> lr.Entry:
        return lr.find_entry(self.lock, self.step(name)["entry"])

    def choose_backend(self, name: str) -> str:
        """The backend of a new step: its own, or ``auto`` (the entry's first ready one); exit 4 when not ready."""
        sdef, entry = self.pdef.steps[name], lr.find_entry(self.lock, self.pdef.steps[name].entry)
        wanted = sdef.backend or "auto"
        if wanted == "eks":
            raise lr.CatalogError(output.EXIT_NOT_FOUND, f"step {name}: the EKS front door is not available to "
                                                         "pipelines in this version; use backend batch or local",
                                  step=name)
        if wanted == "local":
            self.local_ready(name, entry)
            return "local"
        reasons = []
        for backend in (["batch"] if wanted == "batch" else entry.preferred):
            if backend == "batch":
                ready = self.batch.readiness(entry)
                if ready["state"].startswith("ready"):
                    if ready["state"] != "ready":
                        self.out.warn(f"step {name}: {entry.id} is {ready['state']}"
                                      + (": outputs are kept for CLI runs only, and logs need AWS credentials"
                                         if ready["state"] == "ready (legacy)" else
                                         f" (deployed {ready.get('deployed_marker')}, this checkout {entry.marker})"))
                    return "batch"
                reasons.append(f"batch: {ready['state']} ({ready['reason']})")
            elif backend == "eks" and entry.backend("eks") is not None:
                reasons.append("eks: not available to pipelines in this version")
        hint = "Run that step on this machine instead: backend: local in a pipeline file" \
            if entry.backend("local") is not None else None
        raise lr.CatalogError(output.EXIT_NOT_FOUND, f"step {name}: {entry.id} is not ready on "
                                                     f"{'AWS Batch' if wanted == 'batch' else 'any backend'}: "
                                                     + "; ".join(reasons or ["no backend declared"]),
                              hint=hint, step=name)

    def local_ready(self, name: str, entry: lr.Entry) -> None:
        lr.require_local_backend(entry)
        from pai.edh import cmd_container as containers

        try:
            containers.find_runtime(self.local_options.runtime, self.machine.environ, self.machine.which)
        except containers.ContainerError as err:
            raise lr.CatalogError(output.EXIT_USAGE, f"step {name}: {err.message}", lr.INSTALL_HINT,
                                  kind="needs-runtime", step=name) from None

    def _set_values(self, name: str) -> dict:
        values = {}
        for key, value in self.pdef.steps[name].set.items():
            rendered = _substitute(value, self.record.get("params") or {}, f"steps.{name}.set.{key}")
            if rendered is not None:
                values[key] = rendered
        return values

    def batch_settings(self):
        try:
            return self.batch.settings
        except Exception:  # noqa: BLE001 - only used for the local run directory and the Region
            return self.obj.get("settings")

    def _local_definition(self, entry: lr.Entry) -> dict | None:
        """The deployed definition of an entry that runs locally (its digest and constants), when EDH answers."""
        if entry.backend("batch") is None:
            return None
        try:
            definitions = self.batch.definitions()
        except Exception as exc:  # noqa: BLE001 - a local step works without EDH
            if lr.as_catalog_error(exc) is None:
                raise
            self.out.warn("cannot read the deployed definitions from EDH: local steps use the catalog's image")
            return None
        from pai.edh import cmd_batch

        return lr.pick_definition(definitions, entry.id, cmd_batch._batch_setting(self.batch_settings(), "name_prefix"))

    def resolve(self, name: str) -> Resolved:
        """The values and inputs of a step that has not started, from the pipeline document (memoized)."""
        key = (name, self.step(name)["run_id"])
        if key in self.memo:
            return self.memo[key]
        sdef, step = self.pdef.steps[name], self.step(name)
        entry = self.entry(name)
        preset, values = lr.resolve_settings(entry, sdef.preset, self._set_values(name))
        lr.check_rules(entry, values, entry.gpus)
        preset_s = lr.resolve_max_runtime(entry, preset)
        seconds = lr.resolve_max_runtime(entry, preset, sdef.max_runtime, allow_long=True,
                                         flag=f"steps.{name}.max_runtime")
        ready, definition, bucket = None, None, None
        if step["backend"] == "batch":
            ready = self.batch.readiness(entry)
            if not ready["state"].startswith("ready"):
                raise lr.CatalogError(output.EXIT_NOT_FOUND, f"step {name}: {entry.id} is {ready['state']} on AWS "
                                                             f"Batch: {ready['reason']}", step=name)
            definition = ready["definition"]
            bucket = self.batch.outputs_bucket(definition)
        else:
            definition = self._local_definition(entry)
        bindings = self._bind_inputs(name, entry, step["backend"], bucket, definition=definition)
        resolved = Resolved(entry=entry, preset=preset, values=values, max_runtime_s=seconds, preset_s=preset_s,
                            ready=ready, definition=definition, bucket=bucket, bindings=bindings)
        self.memo[key] = resolved
        return resolved

    def producer(self, name: str) -> dict:
        """What a consumer needs from a producer step: its settings (attributes), its inputs (``derive``), and
        where its outputs are. A producer that started is read from its run record (what really ran)."""
        step = self.step(name)
        record = run_record_of(step["run_id"])
        if record is not None:
            entry = self.entry(name)
            settings = {}
            for key, spec in entry.settings.items():
                recorded = record.get("settings") or {}
                if key in recorded:
                    settings[key] = recorded[key]
                elif isinstance(spec, dict) and spec.get("env") in recorded:
                    settings[key] = recorded[spec["env"]]
            inputs = {k: (v or {}).get("uri") for k, v in (record.get("inputs") or {}).items()}
            outputs = record.get("outputs") or {}
            bucket = lr.split_s3(outputs["uri"])[0] if lr.S3_RE.match(str(outputs.get("uri") or "")) else None
            return {"settings": settings, "inputs": inputs, "bucket": bucket, "local_dir": outputs.get("local_dir")}
        resolved = self.resolve(name)
        local_dir = None
        if step["backend"] == "local":
            local_dir = str(lr.runs_base(self.local_options, self.batch_settings(), self.machine) / step["run_id"])
        return {"settings": dict(resolved.values), "inputs": {k: b.uri for k, b in resolved.bindings.items()},
                "bucket": resolved.bucket, "local_dir": local_dir}

    def _bind_inputs(self, name: str, entry: lr.Entry, backend: str, bucket: str | None, *,
                     definition: Mapping | None) -> dict:
        sdef = self.pdef.steps[name]
        params = self.record.get("params") or {}
        bindings = {}
        for key, raw in sdef.inputs.items():
            producer_name = self.data[name].get(key)
            if producer_name:
                bindings[key] = self._bind_producer(name, entry, key, producer_name, backend)
                continue
            value = _substitute(raw.strip(), params, f"steps.{name}.inputs.{key}")
            if value not in (None, ""):
                bindings[key] = lr.bind_uri(entry, key, str(value))
        for key, spec in entry.inputs.items():
            if key in bindings or not isinstance(spec, dict) or not spec.get("derive"):
                continue
            derived = self._derive(spec["derive"], bindings)
            if derived:
                bindings[key] = lr.bind_uri(entry, key, derived)
        missing = []
        for key, spec in entry.inputs.items():
            if key in bindings or not isinstance(spec, dict) or not spec.get("required"):
                continue
            default = lr._deployed_input_default(entry, key, definition)
            if default:
                bindings[key] = lr.bind_uri(entry, key, default)
            else:
                missing.append(entry.input_flag(key))
        if missing:
            raise lr.CatalogError(output.EXIT_USAGE, f"step {name}: {entry.id} needs {', '.join(missing)} (inputs in "
                                                     "the pipeline)", step=name)
        lr.check_same_bucket(entry, bindings, bucket if backend == "batch" else None,
                             self.out if backend == "batch" else None)
        return bindings

    def _bind_producer(self, name: str, entry: lr.Entry, key: str, producer_name: str, backend: str):
        producer_step = self.step(producer_name)
        producer = lr.find_entry(self.lock, producer_step["entry"])
        info = self.producer(producer_name)
        spec = entry.inputs.get(key) or {}
        kinds = [str(k) for k in spec.get("kinds") or []]
        kind = next((k for k in kinds if k in producer.produced_kinds), None)
        if kind:
            attributes = lr.producer_attributes(producer, kind, info["settings"])
            lr.check_requirements(entry, key, attributes, f"step {producer_name} ({producer.id})", self.out)
        origin = {"from_run": producer_step["run_id"], "from_step": producer_name, "from_entry": producer.id,
                  "kind": kind}
        if producer_step.get("backend") == "local":
            if backend != "local":
                raise lr.CatalogError(output.EXIT_USAGE, f"step {name} reads the outputs of step {producer_name}, "
                                                         "which runs on this machine: a cloud step cannot read them. "
                                                         f"Run {name} with backend: local, or {producer_name} on Batch",
                                      step=name)
            if not (spec.get("local") or {}).get("mount"):
                raise lr.CatalogError(output.EXIT_USAGE, f"step {name}: {entry.id} cannot read {entry.input_flag(key)} "
                                                         "from a local directory, so it cannot follow the local step "
                                                         f"{producer_name}", step=name)
            return lr.InputBinding(key=key, local_dir=str(Path(info["local_dir"]) / "outputs" / "0"), **origin)
        if not info["bucket"]:
            raise lr.CatalogError(output.EXIT_NOT_FOUND, f"step {name}: the outputs bucket of step {producer_name} is "
                                                         "unknown, so its outputs prefix cannot be named",
                                  hint="Set edh.runs.outputsBucket (pai edh init writes it).", step=name)
        return lr.bind_uri(entry, key, lr.producer_prefix(info["bucket"], producer.id, producer_step["run_id"]),
                           **origin)

    def _derive(self, template: str, bindings: Mapping) -> str | None:
        missing = False

        def one(match):
            nonlocal missing
            binding = bindings.get(match.group(1))
            value = None
            if binding is not None and binding.from_step:
                value = self.producer(binding.from_step)["inputs"].get(match.group(2))
            if not value:
                missing = True
                return ""
            return str(value)

        text = DERIVE_RE.sub(one, template)
        return None if missing else text

    def render(self, name: str, *, final: bool = False) -> StepPlan:
        """The exact request of one step that has not started: the EDH form, or the local container command."""
        step = self.step(name)
        resolved = self.resolve(name)
        entry = resolved.entry
        if resolved.max_runtime_s > resolved.preset_s and not final:
            self.out.warn(f"step {name} may run {lr.human_duration(resolved.max_runtime_s)}, longer than the "
                          f"{resolved.preset} preset's {lr.human_duration(resolved.preset_s)} (the pipeline sets "
                          "max_runtime)")
        meta = lr.run_meta(preset=resolved.preset, parents=[self.step(p)["run_id"] for p in self.parents[name]],
                           pipeline=self.record["prun_id"], step=name, user=self.user(),
                           submitted=lr.iso(self.now()) if final else None, git=self.git)
        request = lr.RunRequest(entry=entry, run_id=step["run_id"], preset=resolved.preset, settings=resolved.values,
                                inputs=resolved.bindings, max_runtime_s=resolved.max_runtime_s, meta=meta)
        plan = StepPlan(name=name, entry=entry, backend=step["backend"], request=request, ready=resolved.ready,
                        bucket=resolved.bucket)
        if step["backend"] == "batch":
            dependencies = [self.step(p)["job_id"] for p in self.parents[name]
                            if self.step(p).get("backend") == "batch" and self.step(p).get("state") in IN_FLIGHT
                            and self.step(p).get("job_id")]
            plan.form = self.batch.form(request, resolved.ready, dependencies=dependencies, bucket=resolved.bucket)
            plan.price = self.batch.price(entry, resolved.ready, resolved.preset, resolved.max_runtime_s)
        else:
            plan.price = {"hourly": None, "currency": "USD", "source": "unknown", "instance_type": None,
                          "expected": 0.0, "cap": 0.0, "local": True}
            try:
                plan.local = lr.plan_local(request, self.local_options, self.machine, definition=resolved.definition,
                                           lock=self.lock, settings=self.batch_settings(), pending_ok=not final)
            except lr.CatalogError as err:
                err.step = err.step or name
                raise
        return plan

    # -- Batch status -------------------------------------------------------------------------------------------

    def _submitted_at(self, name: str) -> datetime | None:
        record = run_record_of(self.step(name).get("run_id")) or {}
        return (lr.parse_iso(record.get("submitted_at")) or lr.parse_iso(record.get("created_at"))
                or lr.parse_iso(self.record.get("created_at")))

    def refresh(self, force: bool = False) -> None:
        """One EDH listing for every Batch step in flight (at most once a minute unless ``force``)."""
        names = [n for n in self.order if self.step(n).get("backend") == "batch" and self.step(n).get("state") in
                 IN_FLIGHT]
        if not names:
            return
        now = self.now()
        if not force and self.last_listing and (now - self.last_listing).total_seconds() < POLL_SECONDS:
            return
        oldest = min((t for t in (self._submitted_at(n) for n in names) if t), default=now)
        since = (now - oldest).total_seconds() + 3600
        jobs = self.batch.jobs(since)
        self.last_listing = now
        by_id = {j.get("jobId"): j for j in jobs if isinstance(j, dict)}
        self.listed.update(by_id)
        changed = False
        for name in names:
            step = self.step(name)
            job = by_id.get(step.get("job_id")) if step.get("job_id") else None
            if job is None and not step.get("job_id"):  # submitted, reply lost: look for its run id
                named = sorted((j for j in jobs if j.get("jobName") == step["run_id"]),
                               key=lambda j: j.get("createdAt") or 0)
                job = named[-1] if named else None
                if job is None:
                    continue
                step["job_id"] = job.get("jobId")
                changed = True
            if job is None:
                count, first = self.misses.get(name, (0, now))
                self.misses[name] = (count + 1, first)
                if count + 1 < LOST_LISTINGS or (now - first).total_seconds() < LOST_SECONDS:
                    continue
                job = self._in_queue(name, since)
                if job is None:
                    step["state"] = "lost"
                    self.note(name, kind="lost", detail="the job vanished from EDH's listing")
                    changed = True
                    self.event(name)
                    continue
            self.misses.pop(name, None)
            state, kind, detail, code = batch_state(job)
            before = (step.get("state"), (self.details.get(name) or {}).get("detail"))
            self.note(name, kind=kind, detail=detail, exit_code=code)
            if (state, detail) != before:
                step["state"] = state
                changed = True
                self.event(name)
        if changed:
            self.save()

    def _in_queue(self, name: str, since_seconds: float) -> dict | None:
        """The step's job in a listing of its own queue: EDH's default listing leaves out DISABLED queues (the
        front door's kill switch); a named queue is listed anyway."""
        from pai.edh import cmd_batch

        step = self.step(name)
        queue = ((run_record_of(step.get("run_id")) or {}).get("backend") or {}).get("queue")
        if not queue or not step.get("job_id"):
            return None
        try:
            jobs = cmd_batch.own_jobs(self.batch.client, int(min(max(since_seconds, 3600), MAX_LISTING_HOURS * 3600)),
                                      queue=queue)
        except Exception as exc:  # noqa: BLE001 - only a second look
            if lr.as_catalog_error(exc) is None:
                raise
            return None
        found = next((j for j in jobs if j.get("jobId") == step["job_id"]), None)
        if found is not None:
            self.listed[found["jobId"]] = found
            self.misses.pop(name, None)
        return found

    def watch_refresh(self) -> None:
        """``refresh`` while watching: a few transient EDH failures only delay the next look."""
        try:
            self.refresh()
            self.listing_failures = 0
        except Exception as exc:  # noqa: BLE001 - mapped below
            err = lr.as_catalog_error(exc)
            if err is None or err.code not in (output.EXIT_EDH_ERROR, output.EXIT_TIMEOUT, output.EXIT_TRANSPORT):
                raise
            self.listing_failures += 1
            if self.listing_failures >= 5:
                raise
            self.last_listing = self.now()
            self.out.warn(f"EDH did not answer the job listing ({err.message}); trying again in a minute")

    # -- execution --------------------------------------------------------------------------------------------

    def submit_batch(self, name: str) -> None:
        from pai.edh import cmd_batch

        plan = self.render(name, final=True)
        step = self.step(name)
        step.update(state="submitted", job_id=None)
        self.save()  # before the POST: a crash leaves the run id for `resume` to look up
        settings = self.batch.settings
        now = lr.iso(self.now())
        record = lr.run_record(plan.request, backend={"kind": "batch", "queue": plan.form["job_queue"],
                                                      "definition_arn": plan.form["job_definition"],
                                                      "revision": plan.ready["definition"].get("revision")},
                               image={"uri": lr.definition_image(plan.ready["definition"]), "base_uri": None,
                                      "contract": "v1" if plan.ready.get("contract") else "none"},
                               request_form=plan.form, tool="pipeline", user=cmd_batch._user(settings, self.batch.client),
                               cluster_id=getattr(settings, "cluster_id", None), price=_record_price(plan.price),
                               outputs={"uri": lr.producer_prefix(plan.bucket, plan.entry.id, step["run_id"])
                                        if plan.bucket else None,
                                        "records_uri": (plan.ready.get("contract") or {}).get("records"),
                                        "local_dir": None},
                               attempts=(plan.price or {}).get("attempts") or 1, created_at=now)
        if record["outputs"]["uri"] is None:
            del record["outputs"]["uri"]
        record.update(state="submitting", dependencies=[d for d in plan.form.get("job_dependencies", "").split(",")
                                                        if d])
        record_file = lr.local_record_path(plan.request.run_id)
        lr.write_private_json(record_file, record)  # the life cycle of `pai edh run`: submitting, then submitted
        try:
            job_id = self.batch.submit(plan.form)
        except lr.CatalogError as err:
            if err.code not in (output.EXIT_TIMEOUT, output.EXIT_TRANSPORT):
                step["state"] = "failed"  # refused: no job exists, so `resume` keeps the run id
                self.note(name, kind="submit-failed", detail="EDH refused the job", reason=err.message)
                record["state"] = "refused"
                lr.write_private_json(record_file, record)
            self.save()
            err.step = name
            raise
        step["job_id"] = job_id
        self.note(name, kind=None, detail="submitted")
        self.save()
        record["edh"]["job_id"] = job_id
        record.update(state="submitted", submitted_at=lr.iso(self.now()))
        lr.write_private_json(record_file, record)
        self.event(name)

    def run_local(self, name: str) -> None:
        step = self.step(name)
        try:
            plan = self.render(name, final=True)
        except lr.CatalogError as err:
            step["state"] = "failed"  # nothing started: `resume` keeps the run id
            self.note(name, kind="not-started", detail="could not start", reason=err.message)
            self.save()
            err.step = name
            raise
        step["state"] = "running"
        self.note(name, detail=f"running on this machine ({plan.local.runtime.name})")
        self.save()
        self.event(name)
        record = lr.run_record(plan.request, backend={"kind": "local", "runtime": plan.local.runtime.name},
                               image={"uri": plan.local.image, "base_uri": None, "contract": plan.local.contract},
                               request_form={"argv": plan.local.argv, "env_names": sorted(plan.local.env)},
                               tool="pipeline", user=self.user(), cluster_id=getattr(self.batch_settings(),
                                                                                     "cluster_id", None),
                               outputs={"records_uri": f"file://{plan.local.run_dir}/record",
                                        "local_dir": str(plan.local.run_dir)},
                               created_at=lr.iso(self.now()))
        for warning in plan.local.warnings:
            self.out.warn(f"step {name}: {warning}")
        try:
            result = lr.execute_local(plan.local, self.machine, self.out, settings=self.batch_settings(),
                                      record=record)
        except lr.CatalogError as err:  # the pull or the runtime failed: the container never started
            step["state"] = "failed"
            self.note(name, kind="not-started", detail="could not start", reason=err.message)
            self.save()
            err.step = name
            raise
        step["state"] = result.state if result.state in ("succeeded", "cancelled", "timed-out") else "failed"
        self.note(name, kind=result.kind, reason=result.reason, exit_code=result.exit_code,
                  detail=result.result or result.reason or f"exit {result.exit_code}")
        self.save()
        self.event(name)
        if result.state == "cancelled" and result.reason and "Ctrl-C" in result.reason:
            raise KeyboardInterrupt

    def stale_local_steps(self) -> list:
        """Local steps recorded as running while this process holds the run's lock: the command that started them
        ended without recording the outcome (a crash, a closed terminal). Their container may still be running."""
        stale = [n for n in self.order if self.step(n).get("backend") == "local"
                 and self.step(n).get("state") == "running"]
        for name in stale:
            self.out.warn(f"step {name} was started on this machine by a command that ended without recording the "
                          f"outcome; if its container still runs, stop it: {self.local_options.runtime or 'podman'} "
                          f"stop {self.step(name)['run_id']}")
        return stale

    def blocked_by(self, name: str) -> str | None:
        """The parent whose failure means this step can never start, or None."""
        for parent in self.parents[name]:
            if self.step(parent).get("state") in FAILED:
                return parent
        return None

    def can_start(self, name: str) -> bool:
        step = self.step(name)
        for parent in self.parents[name]:
            other = self.step(parent)
            if other.get("state") == "succeeded":
                continue
            if (step["backend"] == "batch" and other.get("backend") == "batch" and other.get("state") in IN_FLIGHT
                    and other.get("job_id")):
                continue  # AWS Batch waits for it (job_dependencies)
            return False
        return True

    def advance(self) -> int:
        """Start every step that can start, follow them with ``watch``, and return the exit code."""
        self.refresh()
        while True:
            progressed = False
            for name in self.order:
                step = self.step(name)
                if step.get("state") != PENDING:
                    continue
                parent = self.blocked_by(name)
                if parent is not None:
                    step["state"] = "skipped"
                    self.note(name, kind="dependency-failed", detail=f"not started: step {parent} did not succeed")
                    self.save()
                    self.event(name)
                    progressed = True
                    continue
                if not self.can_start(name):
                    continue
                if step["backend"] == "batch":
                    self.submit_batch(name)
                else:
                    self.run_local(name)
                progressed = True
            if all(self.step(n).get("state") in DONE for n in self.order):
                break
            if progressed:
                continue
            in_flight = any(self.step(n).get("state") in IN_FLIGHT and self.step(n).get("backend") == "batch"
                            for n in self.order)
            if not self.watch or not in_flight:
                break
            waited = (self.now() - self.last_listing).total_seconds() if self.last_listing else POLL_SECONDS
            self.sleep(max(1, POLL_SECONDS - int(waited)))
            self.watch_refresh()
        return self.exit_code()

    def failed_step(self) -> str | None:
        for name in self.order:
            if self.step(name).get("state") in FAILED:
                return name
        return None

    def exit_code(self) -> int:
        failed = self.failed_step()
        if failed is not None:
            step, detail = self.step(failed), self.details.get(failed) or {}
            text = detail.get("detail") or detail.get("reason")
            raise lr.CatalogError(lr.EXIT_RUN_FAILED, f"step {failed} ({step.get('entry')}) {step.get('state')}"
                                                      + (f": {text}" if text else ""),
                                  hint=f"pai edh pipeline status {self.record['prun_id']} shows the log tail; "
                                       f"pai edh pipeline resume {self.record['prun_id']} runs the failed steps "
                                       "again", kind=self.kind_of(failed) or "exit-code", step=failed,
                                  data=self.view())
        return output.EXIT_OK


def _record_price(price: Mapping | None) -> dict:
    """The ``price`` of a run record (``pai.edh.run/v1``): the plan's price without its display-only fields."""
    price = dict(price or {})
    return {k: price.get(k) for k in ("hourly", "currency", "source", "instance_type", "expected", "cap")}


# ----------------------------------------------------------------------------------------------- shared steps

def _lock(ctx: click.Context, out: lr.Out) -> dict:
    """The catalog lock: one handed in through ctx.obj, else ``edh.catalog.lock``, else the checkout's."""
    obj = ctx.find_object(dict) or {}
    settings = obj.get("settings")
    if settings is None and obj.get("lock") is None and obj.get("lock_path") is None:
        settings, _ = lr.settings_and_client(ctx)  # no network: only reads the team's settings
    return lr.catalog_lock(obj, settings)


def reload_pipeline(record: Mapping, lock: Mapping) -> PipelineDef:
    """The pipeline document of a pipeline run, again: its file, else the lock's pipeline; exit 8 when it
    changed since the run started (its steps would no longer match the record)."""
    pipeline = record.get("pipeline") or {}
    pdef = load_pipeline(pipeline["file"] if pipeline.get("file") else str(pipeline.get("id")), lock)
    if pdef.digest != pipeline.get("digest"):
        raise lr.CatalogError(output.EXIT_CONFLICT, f"pipeline {pdef.id} changed since pipeline run "
                                                    f"{record.get('prun_id')} started",
                              hint=f"Start it again: pai edh pipeline run {pipeline.get('file') or pdef.id}")
    return pdef


def _plan_lines(engine: Engine, plans: list) -> list:
    rows = []
    for plan in plans:
        step = engine.step(plan.name)
        price = plan.price or {}
        rows.append({"step": plan.name, "entry": plan.entry.id, "preset": plan.request.preset,
                     "backend": plan.backend, "run": step["run_id"], "after": ",".join(engine.parents[plan.name]) or "-",
                     "max": lr.human_duration(plan.request.max_runtime_s),
                     "expected": "local" if price.get("local") else
                     (f"~{_money(price.get('expected'))}" if price.get("expected") is not None else "?"),
                     "cap": "-" if price.get("local") else _money(price.get("cap"))})
    return _table(rows, [("step", "STEP"), ("entry", "ENTRY"), ("preset", "PRESET"), ("backend", "BACKEND"),
                         ("run", "RUN ID"), ("after", "AFTER"), ("max", "MAX"), ("expected", "EXPECTED"),
                         ("cap", "CAP")])


def _totals(plans: list) -> dict:
    cloud = [p.price or {} for p in plans if not (p.price or {}).get("local")]
    expected = [p.get("expected") for p in cloud]
    caps = [p.get("cap") for p in cloud]
    hourly = sorted({(p.get("instance_type"), p.get("hourly"), p.get("source")) for p in cloud
                     if p.get("hourly") is not None}, key=str)
    return {"expected": round(sum(expected), 2) if cloud and all(e is not None for e in expected) else None,
            "cap": round(sum(caps), 2) if cloud and all(c is not None for c in caps) else None,
            "currency": "USD", "prices": [{"instance_type": i, "hourly": h, "source": s} for i, h, s in hourly],
            "local_steps": sum(1 for p in plans if (p.price or {}).get("local"))}


def _show_plan(out: lr.Out, engine: Engine, plans: list, totals: dict) -> None:
    record = engine.record
    pipeline = record["pipeline"]
    title = engine.pdef.title if engine.pdef is not None else ""
    out.info(f"pipeline  {pipeline['id']} v{pipeline['version']}" + (f" · {title}" if title else ""))
    out.info(f"run       {record['prun_id']} · mode {record['mode']}")
    for line in _plan_lines(engine, plans):
        out.info(line)
    prices = ", ".join(f"{p['instance_type']} ${p['hourly']:.2f}/h ({p['source']})" for p in totals["prices"])
    out.info(f"total     expected {('~' + _money(totals['expected'])) if totals['expected'] is not None else 'unknown'}"
             f" · at most {_money(totals['cap']) if totals['cap'] is not None else 'unknown'}"
             + (f" · {prices} On-Demand" if prices else "")
             + (f" · {totals['local_steps']} step(s) on this machine (no extra cloud cost)"
                if totals["local_steps"] else ""))


def _next_lines(prun: str, watching: bool) -> list:
    lines = [f"status:  pai edh pipeline status {prun}"]
    if not watching:
        lines.append(f"follow:  pai edh pipeline resume {prun} --watch   (continues where it stopped)")
    lines.append(f"cancel:  pai edh pipeline cancel {prun}")
    return lines


def _drive(engine: Engine, prun: str) -> int:
    """``advance`` with the interrupt and refusal texts of ``run`` and ``resume``."""
    try:
        return engine.advance()
    except KeyboardInterrupt:
        engine.save()
        raise lr.CatalogError(lr.EXIT_INTERRUPTED, "interrupted; nothing was cancelled",
                              hint="\n".join(_next_lines(prun, False)), data=engine.view()) from None
    except lr.CatalogError as err:
        err.data = err.data or engine.view()
        if err.code != lr.EXIT_RUN_FAILED:
            err.hint = (err.hint + "\n" if err.hint else "") + f"Then: pai edh pipeline resume {prun}"
        raise


# ----------------------------------------------------------------------------------------------- commands

_json_option = click.option("--json", "as_json", is_flag=True, help="Print pai.edh/v1 JSON (JSON Lines with --watch).")


@click.group(name="pipeline")
def pipeline():
    """Chains of catalog runs: AWS Batch steps through EDH, and steps on this machine.

    \b
    pai edh pipeline list                               the pipelines of the catalog, and your pipeline runs
    pai edh pipeline show g1-velocity-train-eval        steps, wiring and parameters
    pai edh pipeline run g1-velocity-train-eval --watch
    pai edh pipeline status @last                       steps, states and the failed step's log tail
    pai edh pipeline resume @last --watch               continue; failed steps run again with new run ids
    pai edh pipeline cancel @last
    """


@pipeline.command("list")
@_json_option
@click.pass_context
def list_cmd(ctx, as_json):
    """List the catalog's pipelines and the pipeline runs recorded on this machine."""

    def body(out):
        lock = _lock(ctx, out)
        pipelines = []
        for pid, record in sorted((lock.get("pipelines") or {}).items()):
            doc = compiled_pipeline_doc(pid, record)
            pipelines.append({"id": pid, "version": doc.get("version"), "title": doc.get("title"),
                              "steps": len(doc.get("steps") or {}),
                              "enabled_by_default": record.get("enabled_by_default", True)})
        runs = []
        try:
            paths = sorted(pipelines_dir().glob("*.json"))
        except OSError:
            paths = []
        for path in paths:
            try:
                record = lr.read_private_json(path)
            except lr.CatalogError:
                continue
            runs.append({"prun_id": record.get("prun_id"), "pipeline": (record.get("pipeline") or {}).get("id"),
                         "mode": record.get("mode"), "state": overall_state(record),
                         "created_at": record.get("created_at")})
        runs.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)

        def human(data):
            if data["pipelines"]:
                for line in _table(data["pipelines"], [("id", "PIPELINE"), ("version", "V"), ("steps", "STEPS"),
                                                       ("title", "TITLE")]):
                    click.echo(line)
            else:
                out.info("The catalog has no pipelines.")
            if data["runs"]:
                click.echo("")
                for line in _table(data["runs"][:20], [("prun_id", "PIPELINE RUN"), ("pipeline", "PIPELINE"),
                                                       ("mode", "MODE"), ("state", "STATE"),
                                                       ("created_at", "CREATED")]):
                    click.echo(line)

        return {"pipelines": pipelines, "runs": runs}, human

    lr.run_body(ctx, "pipeline.list", as_json, body)


@pipeline.command("show")
@click.argument("ref", metavar="ID|FILE")
@_json_option
@click.pass_context
def show_cmd(ctx, ref, as_json):
    """Show a pipeline: its steps, their entries, wiring and parameters (offline)."""

    def body(out):
        lock = _lock(ctx, out)
        pdef = load_pipeline(ref, lock)
        order, parents, data = check_pipeline(pdef, lock)
        steps = []
        for name in order:
            step = pdef.steps[name]
            entry = lr.find_entry(lock, step.entry)
            steps.append({"step": name, "entry": step.entry, "title": entry.title,
                          "preset": step.preset or entry.default_preset, "backend": step.backend,
                          "after": parents[name], "inputs": dict(step.inputs), "set": dict(step.set),
                          "max_runtime": step.max_runtime})
        result = dict(pdef.view(), params=pdef.params, steps=steps,
                      mode=MODE_BATCH if all(s["backend"] in ("auto", "batch") for s in steps) else MODE_DRIVER)

        def human(d):
            click.echo(f"{d['id']} v{d['version']}: {d['title']}")
            for name, spec in d["params"].items():
                default = spec.get("default")
                click.echo(f"  param {name} ({spec.get('type')})" + (" required" if spec.get("required") else "")
                           + (f" [default: {default}]" if default is not None else ""))
            for line in _table([dict(s, after=",".join(s["after"]) or "-",
                                     inputs=", ".join(f"{k}={v}" for k, v in s["inputs"].items()) or "-")
                                for s in d["steps"]],
                               [("step", "STEP"), ("entry", "ENTRY"), ("preset", "PRESET"), ("backend", "BACKEND"),
                                ("after", "AFTER"), ("inputs", "INPUTS")]):
                click.echo(line)
            click.echo("mode: batch-dependencies when every step resolves to AWS Batch at run time, else driver"
                       if d["mode"] == MODE_BATCH else "mode: driver (a step runs on this machine)")

        return result, human

    lr.run_body(ctx, "pipeline.show", as_json, body)


_local_pipeline_options = [
    click.option("--aws-profile", default=None, metavar="NAME",
                 help="Local steps: mount ~/.aws read-only and use this AWS profile in the container."),
    click.option("--runtime", "runtime_choice", type=click.Choice(("podman", "docker")), default=None,
                 help="Local steps: container runtime (default: podman, else docker)."),
    click.option("--out", "out_dir", default=None, metavar="DIR",
                 help="Local steps: folder of the run directories (default: edh.runs.localDir or ~/pai-runs)."),
]


def _with_local_options(func):
    for option in reversed(_local_pipeline_options):
        func = option(func)
    return func


@pipeline.command("run")
@click.argument("ref", metavar="ID|FILE")
@click.option("--set", "set_pairs", multiple=True, metavar="NAME=VALUE", help="A pipeline parameter (repeatable).")
@click.option("--dry-run", is_flag=True, help="Plan read-only and print the exact requests; submit and write nothing.")
@click.option("--watch", is_flag=True, help="Follow the steps to the end; the exit code is the outcome.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_with_local_options
@_json_option
@click.pass_context
def run_cmd(ctx, ref, set_pairs, dry_run, watch, yes, aws_profile, runtime_choice, out_dir, as_json):
    """Plan and start a pipeline (a catalog pipeline id or a pipeline file).

    Prints the pipeline run id on stdout. All-Batch pipelines are submitted at once with dependencies; with a step
    on this machine the CLI drives the steps (with --watch to the end, else what can start now; resume continues).
    """
    obj = ctx.find_object(dict) or {}
    local_options = lr.LocalOptions(aws_profile=aws_profile, runtime=runtime_choice, out=out_dir)

    def body(out):
        lock = _lock(ctx, out)
        pdef = load_pipeline(ref, lock)
        order, parents, _data = check_pipeline(pdef, lock)
        params = resolve_params(pdef, set_pairs)
        now = lr.utcnow(obj)
        prun = new_prun_id(pdef.id, now)
        taken: set = set()
        steps = {}
        for name in order:
            run_id = lr.new_run_id(pdef.steps[name].entry, now, lambda rid: rid in taken or lr.local_run_exists(rid))
            taken.add(run_id)
            steps[name] = {"entry": pdef.steps[name].entry, "run_id": run_id, "backend": None, "job_id": None,
                           "state": PENDING, "after": list(parents[name]), "previous_run_ids": []}
        record = {"schema": RECORD_SCHEMA, "prun_id": prun,
                  "pipeline": {"id": pdef.id, "version": pdef.version, "digest": pdef.digest, "file": pdef.file},
                  "params": params, "mode": MODE_DRIVER, "steps": steps, "created_at": lr.iso(now),
                  "updated_at": lr.iso(now)}
        engine = Engine(ctx, out, record, lock, pdef=pdef, watch=watch, local_options=local_options)
        for name in order:
            steps[name]["backend"] = engine.choose_backend(name)
        record["mode"] = MODE_BATCH if all(steps[n]["backend"] == "batch" for n in order) else MODE_DRIVER
        plans = [engine.render(name) for name in order]
        totals = _totals(plans)
        requests = {}
        for plan in plans:
            if plan.form is not None:
                form = dict(plan.form)
                batch_parents = [p for p in parents[plan.name] if steps[p]["backend"] == "batch"]
                if batch_parents and "job_dependencies" not in form:
                    # Job ids exist only once the parents are submitted: the form names where they go.
                    form["job_dependencies"] = ",".join(f"<job id of step {p}>" for p in batch_parents)
                requests[plan.name] = form
            else:
                requests[plan.name] = {"argv": plan.local.argv, "env": plan.local.env} if plan.local else None
        if dry_run:
            data = dict(engine.view(), price=totals, dry_run=True, requests=requests)

            def human(d):
                _show_plan(out, engine, plans, totals)
                for plan in plans:
                    click.echo(f"--- step {plan.name} ({plan.backend})")
                    if plan.form is not None:
                        form = dict(d["requests"][plan.name], envVars=json.loads(plan.form["envVars"]))
                        click.echo(redact(json.dumps(form, indent=2)))
                    elif plan.local is not None:
                        click.echo(redact(shlex.join(plan.local.argv)))
                out.info("dry run: nothing was submitted or written")
            return data, human
        _show_plan(out, engine, plans, totals)
        lr.confirm(out, obj, yes, f"Start {len(order)} step(s) of {pdef.id}?")
        with record_lock(prun) as held:
            if not held:
                raise _busy(prun)
            engine.save()
            out.line(prun)
            code = _drive(engine, prun)
        view = dict(engine.view(), price=totals)

        def human(d):
            if d["state"] != "succeeded":
                for line in _next_lines(prun, watch):
                    out.info(line)
            else:
                out.info(f"pipeline {prun} succeeded")
        return view, human, code

    lr.run_body(ctx, "pipeline.run", as_json, body)


def _log_tail(engine: Engine, name: str, lines: int = 20) -> dict:
    """The last lines of a failed step's log: the local log file, or CloudWatch with the caller's AWS
    credentials; otherwise where to read it."""
    step = engine.step(name)
    record = run_record_of(step.get("run_id")) or {}
    if step.get("backend") == "local":
        folder = (record.get("outputs") or {}).get("local_dir")
        path = Path(str(folder)) / "logs" / "container.log" if folder else None
        try:
            text = path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:] if path else []
        except OSError:
            text = []
        return {"source": "local", "lines": [redact(t) for t in text], "where": str(path) if path else None}
    job_id = step.get("job_id")
    if not job_id:
        return {"source": None, "lines": [], "where": None}
    from pai.edh import cmd_batch

    where = f"pai edh batch logs {job_id} (needs AWS credentials), or the EDH portal: My Batch Jobs > Info"
    try:
        settings = engine.batch.settings
        region = (cmd_batch._arn_region((record.get("backend") or {}).get("definition_arn"))
                  or getattr(settings, "region", None))
        session = cmd_batch.aws_session(settings, region) if region else None
        if session is None:  # without AWS credentials there is nothing to read: say where, with no EDH call
            return {"source": None, "lines": [], "where": where}
        job = engine.listed.get(job_id)
        if job is None:
            submitted = engine._submitted_at(name) or engine.now()
            job = next((j for j in engine.batch.jobs((engine.now() - submitted).total_seconds() + 3600)
                        if j.get("jobId") == job_id), None)
        view = cmd_batch.job_view(job) if job else None
        if not view or not view.get("log_stream"):
            return {"source": None, "lines": [], "where": where}
        logs = session.client("logs", region_name=region)
        reply = logs.get_log_events(logGroupName=view["log_group"], logStreamName=view["log_stream"],
                                    startFromHead=False, limit=lines)
        return {"source": "cloudwatch", "lines": [redact(e.get("message", "").rstrip("\n"))
                                                  for e in reply.get("events") or []],
                "where": f"{view['log_group']} {view['log_stream']}"}
    except Exception:  # noqa: BLE001 - the tail is a convenience: say where to read it instead
        return {"source": None, "lines": [], "where": where}


@pipeline.command("status")
@click.argument("prun", metavar="PIPELINE_RUN")
@_json_option
@click.pass_context
def status_cmd(ctx, prun, as_json):
    """Show the steps of a pipeline run, their states, and the failed step's log tail.

    PIPELINE_RUN is a pipeline run id, a unique prefix of one, or @last.
    """

    def body(out):
        record = find_record(prun)
        lock = _lock(ctx, out)
        with record_lock(record["prun_id"]) as held:
            engine = Engine(ctx, out, record, lock)
            if not held:  # another command is driving this run: show fresh states, write nothing
                engine.save = lambda: None
            try:
                engine.refresh(force=True)
            except Exception as exc:  # noqa: BLE001 - without EDH the recorded states are shown
                err = lr.as_catalog_error(exc)
                if err is None:
                    raise
                out.warn(f"cannot ask EDH for the Batch states ({err.message}); showing the recorded ones")
        view = engine.view()
        failed = engine.failed_step()
        if failed is not None:
            view["log_tail"] = dict(_log_tail(engine, failed), step=failed)

        def human(d):
            click.echo(f"{d['prun_id']} · {d['pipeline']['id']} v{d['pipeline']['version']} · mode {d['mode']} · "
                       f"{d['state']}")
            rows = [dict(s, run=s["run_id"], state=(s["state"] or "") + (f" ({s['kind']})" if s.get("kind") else ""),
                         detail=s.get("detail") or "") for s in d["steps"]]
            for line in _table(rows, [("step", "STEP"), ("entry", "ENTRY"), ("backend", "BACKEND"), ("run", "RUN ID"),
                                      ("state", "STATE"), ("detail", "DETAIL")]):
                click.echo(line)
            tail = d.get("log_tail")
            if tail:
                click.echo(f"\nlog tail of step {tail['step']}" + (f" ({tail['where']})" if tail.get("where") else ""))
                for line in tail["lines"]:
                    click.echo(f"  {line}")
                if not tail["lines"] and tail.get("where"):
                    click.echo(f"  read it with: {tail['where']}")
            if d["state"] in ("failed", "cancelled", "incomplete"):
                out.info(f"resume: pai edh pipeline resume {d['prun_id']}")

        return view, human

    lr.run_body(ctx, "pipeline.status", as_json, body)


def _ran(engine: Engine, name: str) -> bool:
    """Whether a step's run id is used up: a job exists for it, or its local run started."""
    step = engine.step(name)
    if step.get("backend") == "batch":
        return bool(step.get("job_id")) or step.get("state") in IN_FLIGHT
    record = run_record_of(step.get("run_id"))
    folder = ((record or {}).get("outputs") or {}).get("local_dir")
    return record is not None and bool(folder) and Path(str(folder)).exists()


def _prepare_resume(engine: Engine) -> list:
    """Mark what ``resume`` runs again; returns the step names that will (re)start.

    Steps that never ran keep their run id; steps whose run id is used up (they ran and failed, were cancelled,
    ended because a parent failed, or their submission was never confirmed) get a new run id, and the old one is
    kept in ``previous_run_ids``. Every dependant is rendered again when it starts, so it reads the new producer
    prefix and depends on the new job.
    """
    for name in engine.stale_local_steps():
        engine.step(name)["state"] = "lost"
        engine.note(name, kind="lost", detail="the command that ran it ended early")
    taken = {engine.step(n)["run_id"] for n in engine.order}
    rerun, renewed = [], set()
    for name in engine.order:
        step = engine.step(name)
        state = step.get("state")
        parent_renewed = [p for p in engine.parents[name] if p in renewed]
        if state == "succeeded":
            continue
        if state in IN_FLIGHT and step.get("job_id"):
            if parent_renewed:
                raise lr.CatalogError(output.EXIT_CONFLICT, f"step {name} still waits on step {parent_renewed[0]}, "
                                                            "which runs again: AWS Batch fails it by itself in a "
                                                            "moment; resume once it has ended", step=name)
            continue
        if state in FAILED or (state == "submitted" and not step.get("job_id")):
            # A submission that was never confirmed and that EDH's listing does not show (refresh looked) may still
            # exist beyond the listing's window: it gets a new run id rather than a second job with the same one.
            if _ran(engine, name):
                step.setdefault("previous_run_ids", []).append(step["run_id"])
                step["run_id"] = lr.new_run_id(step["entry"], engine.now(),
                                               lambda rid: rid in taken or lr.local_run_exists(rid))
                taken.add(step["run_id"])
                renewed.add(name)
            step.update(state=PENDING, job_id=None)
            engine.details.pop(name, None)
            rerun.append(name)
        elif state == PENDING:
            rerun.append(name)
    engine.memo.clear()
    return rerun


@pipeline.command("resume")
@click.argument("prun", metavar="PIPELINE_RUN")
@click.option("--watch", is_flag=True, help="Follow the steps to the end; the exit code is the outcome.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_with_local_options
@_json_option
@click.pass_context
def resume_cmd(ctx, prun, watch, yes, aws_profile, runtime_choice, out_dir, as_json):
    """Continue a pipeline run: submit what has not started, and run failed steps again with new run ids.

    It first looks every pre-assigned run id up in EDH's listing, so nothing is submitted twice. With --watch it
    also follows steps that are still running. Local steps take --aws-profile, --runtime and --out again.
    """
    obj = ctx.find_object(dict) or {}
    local_options = lr.LocalOptions(aws_profile=aws_profile, runtime=runtime_choice, out=out_dir)

    def body(out):
        record = find_record(prun)
        with record_lock(record["prun_id"]) as held:
            if not held:
                raise _busy(record["prun_id"])
            return _resume(out, find_record(record["prun_id"]))

    def _resume(out, record):
        lock = _lock(ctx, out)
        pdef = reload_pipeline(record, lock)
        engine = Engine(ctx, out, record, lock, pdef=pdef, watch=watch, local_options=local_options)
        engine.refresh(force=True)
        for name in engine.order:
            used = run_record_of(engine.step(name).get("run_id"))
            if used and engine.step(name).get("state") != "succeeded" and \
                    (used.get("entry") or {}).get("digest") != engine.entry(name).short_digest:
                out.warn(f"step {name}: the catalog entry {engine.step(name)['entry']} changed since this pipeline "
                         "run started; it runs with the current one")
        rerun = _prepare_resume(engine)
        in_flight = any(engine.step(n).get("state") in IN_FLIGHT for n in engine.order)
        if not rerun and not (watch and in_flight):
            state = overall_state(engine.record)
            engine.save()
            message = ("every step succeeded; nothing to resume" if state == "succeeded" else
                       "nothing to resume: the remaining steps are still running (add --watch to follow them)")
            return dict(engine.view(), resumed=[]), (lambda d: out.info(message))
        totals = None
        if rerun:
            plans = [engine.render(name) for name in rerun]
            totals = _totals(plans)
            _show_plan(out, engine, plans, totals)
            lr.confirm(out, obj, yes, f"Start {len(rerun)} step(s) of {record['prun_id']} again?")
        engine.save()
        out.line(record["prun_id"])
        code = _drive(engine, record["prun_id"])
        view = dict(engine.view(), resumed=rerun, price=totals)

        def human(d):
            if d["state"] != "succeeded":
                for line in _next_lines(d["prun_id"], watch):
                    out.info(line)
            else:
                out.info(f"pipeline {d['prun_id']} succeeded")
        return view, human, code

    lr.run_body(ctx, "pipeline.resume", as_json, body)


@pipeline.command("cancel")
@click.argument("prun", metavar="PIPELINE_RUN")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@_json_option
@click.pass_context
def cancel_cmd(ctx, prun, yes, as_json):
    """Cancel the queued and running Batch steps of a pipeline run (through EDH), and the steps not started yet.

    Only jobs in your own EDH listing are cancelled; EDH checks the owner again.
    """
    obj = ctx.find_object(dict) or {}

    def body(out):
        record = find_record(prun)
        with record_lock(record["prun_id"]) as held:
            if not held:
                raise _busy(record["prun_id"])
            return _cancel(out, find_record(record["prun_id"]))

    def _cancel(out, record):
        lock = _lock(ctx, out)
        engine = Engine(ctx, out, record, lock)
        engine.refresh(force=True)  # the caller's own listing: only jobs in it are cancelled
        in_flight = [n for n in engine.order if engine.step(n).get("backend") == "batch"
                     and engine.step(n).get("state") in IN_FLIGHT and engine.step(n).get("job_id")]
        listed = set(engine.listed)
        not_started = [n for n in engine.order if engine.step(n).get("state") == PENDING
                       or (engine.step(n).get("state") == "submitted" and not engine.step(n).get("job_id"))]
        for name in not_started:
            if engine.step(name).get("state") == "submitted":
                out.warn(f"step {name}: its submission was never confirmed and EDH does not list it; if a job named "
                         f"{engine.step(name)['run_id']} shows up later (pai edh batch list), cancel it with "
                         "pai edh batch cancel")
        for name in engine.stale_local_steps():  # we hold the lock: no command of ours still runs it
            engine.step(name)["state"] = "cancelled"
            engine.note(name, kind="cancelled", detail="cancelled (its command had ended)")
        if not in_flight and not not_started:
            engine.save()
            return dict(engine.view(), cancelled=[], refused=[]), (lambda d: out.info("nothing to cancel"))
        for name in in_flight:
            step = engine.step(name)
            out.info(f"{name:<12} {step['entry']:<24} job {step.get('job_id')} ({step.get('state')})")
        for name in not_started:
            out.info(f"{name:<12} {engine.step(name)['entry']:<24} not started yet")
        lr.confirm(out, obj, yes, f"Cancel {len(in_flight) + len(not_started)} step(s) of {record['prun_id']}?")
        cancelled, refused = [], []
        user = engine.user() if in_flight else None
        for name in in_flight:
            step = engine.step(name)
            if step.get("job_id") not in listed:
                refused.append(name)
                out.warn(f"step {name}: job {step.get('job_id')} is not in your EDH listing; not cancelled")
                continue
            engine.batch.cancel(step["job_id"], f"{CANCEL_REASON} by {user}" if user else CANCEL_REASON)
            step["state"] = "cancelled"
            engine.note(name, kind="cancelled", detail="cancelled")
            cancelled.append(name)
            engine.save()
        for name in not_started:
            engine.step(name)["state"] = "cancelled"
            engine.note(name, kind="cancelled", detail="cancelled before it started")
            cancelled.append(name)
        engine.save()
        view = dict(engine.view(), cancelled=cancelled, refused=refused)

        def human(d):
            out.info(f"cancelled {len(d['cancelled'])} step(s)" + (f"; {len(d['refused'])} not in your listing"
                                                                   if d["refused"] else ""))
        return view, human

    lr.run_body(ctx, "pipeline.cancel", as_json, body)


def register(group: click.Group) -> None:
    """Add ``pipeline`` to the ``pai edh`` group."""
    group.add_command(pipeline)
