"""Resolve a run request before any EDH call: presets, values, inputs, rules, runtime and the request environment.

The order is fixed (the run command's steps 3 to 6 and 8): the entry's defaults, then the preset, then
``--set KEY=VALUE``, then the typed setting flags. Inputs are bound to S3 URIs (checked against the entry's read
scopes and its producers' prefixes) or to producer runs (checked against the kinds and ``require`` attributes);
derived defaults are filled in; then the entry's rules and the runtime limits are checked. Refusals raise
``RunRefused`` (exit 2) and never quote a value that looks like a secret.

``request_env`` builds the ``envVars`` list in the order the CLI sends it:

- AWS Batch: ``PAI_RUN_ID``, ``PAI_RUN_META``, ``PAI_EDH_TIMEOUT_SECONDS``, the settings in catalog order, the
  inputs, and in legacy mode (a deployed image without the run contract) the rendered ``outputs.env``;
- Amazon EKS: ``PAI_RUN_ID``, ``PAI_RUN_META``, ``PAI_EDH_PROFILE``, ``PAI_EDH_TIMEOUT_SECONDS``, the settings,
  the inputs (the admission policy renders the outputs from the Job name);

and refuses a list above 4096 bytes of JSON.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from pai.edh.catalog import names, values
from pai.edh.catalog.errors import RunRefused
from pai.edh.catalog.model import Entry, Lock
from pai.edh.catalog.names import (
    CONSTANT_ONLY_ENV, ENV_BUDGET_BYTES, ENV_RE, RUN_META_BUDGET_BYTES, duration_seconds, format_duration,
    is_reserved_env, looks_secret, secret_like_name, whole_placeholder,
)
from pai.edh.catalog.runs import RunLayout, check_run_name

FINISHED_BAD = frozenset({"failed", "timed-out", "cancelled", "lost"})
UNFINISHED = frozenset({"submitted", "pending", "runnable", "starting", "running", "queued"})
SECRET_REFUSAL = ("looks like a secret; values are visible in EDH's logs and in the job description. Secrets reach "
                  "a job only through the entry's secrets (a Secrets Manager ARN the deployment configures)")


@dataclass(frozen=True)
class InputBinding:
    """An input bound to an S3 URI, or to the outputs of a producer run (``from_run``)."""

    key: str
    uri: str
    from_run: str | None = None
    kind: str | None = None
    producer: str | None = None
    attributes: dict | None = None
    producer_inputs: dict | None = None   # the producer run's own inputs (for ``derive``)

    @property
    def bucket(self) -> str:
        return names.S3_URI_RE.match(self.uri).group(1)

    @property
    def key_prefix(self) -> str:
        return names.S3_URI_RE.match(self.uri).group(2)

    def record(self) -> dict:
        return {"uri": self.uri, "from_run": self.from_run, "kind": self.kind}


@dataclass
class Resolution:
    entry: Entry
    preset: str
    values: dict                     # setting key -> typed value, or None when unset
    sources: dict                    # setting key -> default, preset, set, flag
    inputs: dict                     # input key -> InputBinding
    max_runtime_s: int
    gpus: int
    missing: list = field(default_factory=list)    # the flags of required values that are still missing
    warnings: list = field(default_factory=list)

    def settings_env(self) -> list:
        """``[{name, value}]`` of every setting with a value, in catalog order."""
        return [{"name": s.env, "value": s.render(self.values[s.key])} for s in self.entry.settings
                if self.values.get(s.key) is not None]

    def inputs_env(self) -> list:
        out = []
        for item in self.entry.inputs:
            binding = self.inputs.get(item.key)
            if binding is None:
                continue
            if item.format == "bucket-prefix":
                out.append({"name": item.spec["env_bucket"], "value": binding.bucket})
                out.append({"name": item.spec["env_prefix"], "value": binding.key_prefix})
            else:
                out.append({"name": item.spec["env"], "value": binding.uri})
        return out

    def workload_env(self) -> list:
        return self.settings_env() + self.inputs_env()

    def record_settings(self) -> dict:
        """The run record's ``settings``: environment name to rendered value."""
        return {item["name"]: item["value"] for item in self.settings_env()}

    def record_inputs(self) -> dict:
        return {key: binding.record() for key, binding in self.inputs.items()}


def _refuse_secret(label: str, value) -> None:
    if isinstance(value, str) and looks_secret(value):
        raise RunRefused(f"{label}: the value {SECRET_REFUSAL}", kind="secret")


def _setting_or_refuse(entry: Entry, key: str):
    setting = entry.setting(key)
    if setting is None:
        known = [s.key for s in entry.settings]
        close = difflib.get_close_matches(key, known, n=1, cutoff=0.6)
        mean = f"; did you mean {close[0]}?" if close else ""
        raise RunRefused(f"{entry.id} has no setting {key!r}{mean} Settings: {', '.join(known) or 'none'}")
    return setting


def parse_sets(entry: Entry, sets) -> dict:
    """``--set KEY=VALUE`` items (or a mapping) as typed values by setting key."""
    out = {}
    items = sets.items() if isinstance(sets, Mapping) else []
    if not isinstance(sets, Mapping):
        for item in sets or ():
            key, sep, value = str(item).partition("=")
            if not sep or not key:
                raise RunRefused(f"--set {item!r}: use KEY=VALUE with the catalog key (for example max_iterations=50)")
            items.append((key.strip(), value))
    for key, value in items:
        setting = _setting_or_refuse(entry, key)
        _refuse_secret(f"--set {key}", value)
        try:
            out[key] = setting.parse(value)
        except ValueError as exc:
            raise RunRefused(str(exc).replace(setting.flag, f"--set {key}", 1)) from None
    return out


def check_runtime(entry: Entry, preset: str | None = None, max_runtime=None, allow_long: bool = False) -> int:
    """The run's max runtime in seconds: the preset's, or ``--max-runtime`` within the rules."""
    chosen = entry.preset(preset)
    if max_runtime in (None, ""):
        return chosen.max_runtime_s
    try:
        seconds = duration_seconds(max_runtime, flag="--max-runtime")
    except ValueError as exc:
        raise RunRefused(str(exc)) from None
    if seconds < names.MIN_RUNTIME_S:
        raise RunRefused("--max-runtime must be at least 60s (EDH's minimum execution timeout)")
    if seconds > entry.max_runtime_s:
        raise RunRefused(f"--max-runtime {format_duration(seconds)} is above the limit of {entry.id} "
                         f"({format_duration(entry.max_runtime_s)})")
    if seconds > chosen.max_runtime_s and not allow_long:
        raise RunRefused(f"--max-runtime {format_duration(seconds)} is above the {chosen.name} preset's "
                         f"{format_duration(chosen.max_runtime_s)}: add --allow-long (at most "
                         f"{format_duration(entry.max_runtime_s)})")
    return seconds


def _deploy_value(deploy: Mapping | None, placeholder: str | None):
    if not placeholder or not deploy:
        return None
    value = deploy.get(placeholder)
    return value if isinstance(value, str) and value else None


def _scope_prefixes(entry: Entry, item, lock: Lock | None, deploy: Mapping | None) -> tuple:
    """``(allowed URI prefixes, labels for the message, unknown)``: the input's read scopes and its producers'
    outputs (and kept copies, unless the input has the same-bucket rule)."""
    allowed, labels, unknown = [], [], False
    resolved_scopes = (deploy or {}).get("scopes") or {}
    for scope in item.scopes:
        spec = resolved_scopes.get(scope) or (lock.scopes.get(scope) if lock else None) or {}
        bucket = spec.get("bucket")
        name = whole_placeholder(bucket) if bucket else None
        if name:
            bucket = _deploy_value(deploy, name)
        if not bucket:
            unknown = True
            labels.append(f"{scope}: s3://<{(name or 'bucket').split('.')[-1].replace('_', '-')}>/{spec.get('prefix', '')}")
            continue
        prefix = f"s3://{bucket}/{spec.get('prefix', '')}"
        allowed.append(prefix)
        labels.append(f"{scope}: {prefix}")
    same_bucket = any(r.get("rule") == "same-bucket" and r.get("input") == item.key for r in entry.rules)
    if item.kinds and lock is None:
        unknown = True  # the producers are listed in the lock
    elif item.kinds:
        producers = sorted({p.id for kind in item.kinds for p in (lock.producers(kind) if lock else [])})
        outputs = _deploy_value(deploy, "outputs.bucket")
        models = None if same_bucket else _deploy_value(deploy, "foundation.models_bucket")
        for producer in producers:
            if outputs:
                allowed.append(f"s3://{outputs}/edh-runs/{producer}/")
            else:
                unknown = True
            if models:
                allowed.append(f"s3://{models}/edh-runs/{producer}/")
        if producers:
            labels.append("runs of " + ", ".join(producers))
    return allowed, labels, unknown


def bind_uri(entry: Entry, key: str, uri: str, *, lock: Lock | None = None, deploy: Mapping | None = None,
             warnings: list | None = None) -> InputBinding:
    """Bind an input to an S3 URI: the format, no secrets, and the read scopes when the buckets are known."""
    item = entry.input(key)
    if item is None:
        raise RunRefused(f"{entry.id} has no input {key!r}; inputs: {', '.join(i.key for i in entry.inputs) or 'none'}")
    _refuse_secret(item.flag, uri)
    kind = "s3-prefix" if item.format == "bucket-prefix" else item.format
    try:
        values.check_s3(uri, kind, item.flag)
    except ValueError as exc:
        raise RunRefused(str(exc)) from None
    allowed, labels, unknown = _scope_prefixes(entry, item, lock, deploy)
    if any(uri.startswith(prefix) for prefix in allowed):
        return InputBinding(key, uri)
    if unknown:
        if warnings is not None:
            warnings.append(f"cannot check {item.flag} against the read scopes here (the buckets are not known on "
                            "this machine); the job's role allows only its scopes")
        return InputBinding(key, uri)
    where = "; ".join(labels) or "none"
    if item.scopes:
        advice = "The PAI admin adds a scope (catalog_s3_scopes) and applies."
    else:
        producers = sorted({p.id for kind in item.kinds for p in (lock.producers(kind) if lock else [])})
        advice = (f"Bind a run of {' or '.join(producers)} (its run id, @last:{producers[0]}, or its outputs prefix)."
                  if producers else "This input reads the outputs of producer runs only.")
    raise RunRefused(f"{item.flag} {uri} is outside the read scopes of {entry.id} ({where}). {advice}", kind="scope")


def produced_attributes(entry: Entry, setting_values: Mapping) -> dict:
    """``{kind: {attribute: value}}`` that a run of ``entry`` with ``setting_values`` produces."""
    out = {}
    for produced in entry.produces:
        attributes = {}
        for name, template in (produced.get("attributes") or {}).items():
            def fill(match):
                ref = match.group(1)
                if not ref.startswith("settings."):
                    return match.group(0)
                value = setting_values.get(ref.split(".", 1)[1])
                if value is None:
                    return match.group(0)
                return ("true" if value else "false") if isinstance(value, bool) else str(value)

            attributes[name] = names.PLACEHOLDER_RE.sub(fill, template)
        out[produced["kind"]] = attributes
    return out


def values_from_record(entry: Entry, settings_env: Mapping) -> dict:
    """Typed setting values from a run record's ``settings`` (environment name to string)."""
    out = {}
    for setting in entry.settings:
        if setting.env in settings_env:
            try:
                out[setting.key] = setting.parse(settings_env[setting.env])
            except ValueError:
                out[setting.key] = settings_env[setting.env]
    return out


def bind_run(entry: Entry, key: str, producer: Entry, run_id: str, *, outputs_bucket: str | None,
             state: str | None = "succeeded", producer_backend: str | None = None,
             consumer_backend: str | None = None, attributes: Mapping | None = None,
             producer_inputs: Mapping | None = None, warnings: list | None = None) -> InputBinding:
    """Bind an input to a producer run's deterministic prefix ``s3://<outputs>/edh-runs/<producer>/<run-id>/``.

    The producer must make a kind the input accepts; it must have succeeded, or be an unfinished AWS Batch run
    that the consumer (on Batch) then depends on; a local run feeds only a local consumer. ``attributes`` are the
    producer run's (``produced_attributes`` of its settings); ``require`` items of severity error refuse, the
    others warn.
    """
    item = entry.input(key)
    if item is None:
        raise RunRefused(f"{entry.id} has no input {key!r}")
    kinds = [k for k in producer.produced_kinds if k in item.kinds]
    if not kinds:
        raise RunRefused(f"{item.flag} expects {' or '.join(item.kinds) or 'an S3 URI'}; {run_id} is a run of "
                         f"{producer.id}, which produces {', '.join(producer.produced_kinds) or 'nothing'}",
                         kind="input-kind")
    if item.format == "s3-uri":
        raise RunRefused(f"{item.flag} takes one object, not a run's outputs folder: pass the object's S3 URI "
                         f"(pai edh runs artifacts {run_id} --uri lists them)", kind="input-kind")
    state = (state or "unknown").lower()
    if state in FINISHED_BAD:
        raise RunRefused(f"{run_id} {state}: its outputs exist only under partial/, which {entry.id} does not read. "
                         "Bind a succeeded run", kind="input-state")
    if producer_backend == "local" and consumer_backend not in (None, "local"):
        raise RunRefused(f"{run_id} ran on this machine; its outputs are local, so it can feed only a --local run",
                         kind="input-state")
    if state != "succeeded":
        if state in UNFINISHED and producer_backend in (None, "batch") and consumer_backend in (None, "batch"):
            if warnings is not None:
                warnings.append(f"{run_id} has not finished: the run waits for it on AWS Batch and fails if it fails")
        else:
            raise RunRefused(f"{run_id} has not succeeded ({state}): wait for it, or use a pipeline",
                             kind="input-state")
    layout = RunLayout(producer.id, run_id, outputs_bucket=outputs_bucket)
    if layout.folder_uri is None:
        raise RunRefused("the outputs bucket is not known on this machine: run pai edh init --refresh, or pass the "
                         f"producer's S3 prefix to {item.flag}")
    kind = kinds[0]
    produced = dict(attributes) if attributes is not None else None
    for req in item.require:
        if produced is None:
            continue
        value = produced.get(req["attribute"])
        if value is None or "{" in str(value):
            if warnings is not None:
                warnings.append(f"cannot check {req['attribute']} of {run_id}; the job checks it again")
            continue
        if "equals" in req:
            ok, wanted = str(value) == req["equals"], req["equals"]
        else:
            ok, wanted = bool(names.compile_pattern(req["matches"]).search(str(value))), f"matching {req['matches']}"
        if ok:
            continue
        message = (f"{item.flag} expects a {kind} with {req['attribute']} {wanted}; run {run_id} has "
                   f"{req['attribute']} {value}")
        if req.get("severity", "error") == "error":
            raise RunRefused(message + ".", kind="input-attribute")
        if warnings is not None:
            warnings.append(message)
    return InputBinding(key, layout.folder_uri, from_run=run_id, kind=kind, producer=producer.id,
                        attributes=produced, producer_inputs=dict(producer_inputs or {}) or None)


def _derive(entry: Entry, item, bindings: dict, vals: dict) -> str | None:
    text = item.derive
    missing = False

    def fill(match):
        nonlocal missing
        parts = match.group(1).split(".")
        if parts[0] == "settings":
            value = vals.get(parts[1])
        else:  # producer.<input>.inputs.<name>
            source = bindings.get(parts[1])
            value = ((source.producer_inputs or {}).get(parts[3]) if source else None)
            if isinstance(value, Mapping):
                value = value.get("uri")
        if value is None:
            missing = True
            return ""
        return str(value)

    result = names.PLACEHOLDER_RE.sub(fill, text)
    return None if missing else result


def resolve(entry: Entry, *, preset: str | None = None, sets=None, flags: Mapping | None = None,
            inputs: Mapping | None = None, max_runtime=None, allow_long: bool = False, lock: Lock | None = None,
            deploy: Mapping | None = None, input_defaults: Mapping | None = None, gpus: int | None = None,
            require_complete: bool = False) -> Resolution:
    """Resolve a request. ``flags`` maps setting keys to values (typed by Click, or text); ``inputs`` maps input
    keys to S3 URIs or ``InputBinding`` objects (``bind_run``). ``deploy`` holds deploy-time values this machine
    knows (``outputs.bucket``, ``foundation.datasets_bucket``, ..., and ``scopes``); ``input_defaults`` the
    resolved input defaults of the deployed definition (environment name to value).

    Missing required values are listed in ``missing`` (the CLI prompts on a terminal); with
    ``require_complete`` they are refused instead."""
    try:
        chosen = entry.preset(preset)
    except Exception as exc:  # noqa: BLE001 - UnknownEntry for a preset is a usage error here
        raise RunRefused(getattr(exc, "message", str(exc))) from None
    warnings: list = []
    vals = {s.key: s.default for s in entry.settings}
    sources = {s.key: "default" for s in entry.settings if s.default is not None}
    for key, value in chosen.settings.items():
        vals[key] = value
        sources[key] = "preset"
    for key, value in parse_sets(entry, sets or ()).items():
        vals[key] = value
        sources[key] = "set"
    for key, value in (flags or {}).items():
        if value is None:
            continue
        setting = _setting_or_refuse(entry, key)
        _refuse_secret(setting.flag, value)
        try:
            vals[key] = setting.parse(value)
        except ValueError as exc:
            raise RunRefused(str(exc)) from None
        sources[key] = "flag"
    for setting in entry.settings:
        if isinstance(vals.get(setting.key), str) and sources.get(setting.key) in ("set", "flag"):
            _refuse_secret(setting.flag, vals[setting.key])

    bindings: dict = {}
    for key, value in (inputs or {}).items():
        if value in (None, ""):
            continue
        if isinstance(value, InputBinding):
            if entry.input(key) is None:
                raise RunRefused(f"{entry.id} has no input {key!r}")
            bindings[key] = value
        else:
            bindings[key] = bind_uri(entry, key, str(value), lock=lock, deploy=deploy, warnings=warnings)
    for item in entry.inputs:
        if item.key in bindings:
            continue
        if item.default:
            name = whole_placeholder(item.default)
            resolved = (input_defaults or {}).get(item.spec.get("env")) or _deploy_value(deploy, name)
            if resolved:
                bindings[item.key] = bind_uri(entry, item.key, resolved, lock=lock, deploy=deploy, warnings=warnings)
                continue
        if item.derive:
            derived = _derive(entry, item, bindings, vals)
            if derived:
                bindings[item.key] = bind_uri(entry, item.key, derived, lock=lock, deploy=deploy, warnings=warnings)

    missing = [s.flag for s in entry.settings if s.required and vals.get(s.key) in (None, "")]
    missing += [i.flag for i in entry.inputs if i.required and i.key not in bindings]
    if missing and require_complete:
        raise RunRefused(f"{entry.id} needs {', '.join(missing)}", kind="missing")

    effective_gpus = entry.gpus if gpus is None else int(gpus)
    from pai.edh.catalog.validate import rule_problem  # the compiler and the CLI evaluate rules the same way

    for rule in entry.rules:
        if rule["rule"] == "same-bucket":
            binding = bindings.get(rule["input"])
            outputs = _deploy_value(deploy, "outputs.bucket")
            if binding is None:
                continue
            if outputs is None:
                warnings.append(f"cannot check that {entry.input(rule['input']).flag} is in the outputs bucket here; "
                                "the job fails if it is not")
            elif binding.bucket != outputs:
                raise RunRefused(rule.get("message") or f"{entry.input(rule['input']).flag} must be in the outputs "
                                                        f"bucket ({outputs})", kind="rule")
            continue
        relevant = rule.get("settings") or ([rule["setting"]] if rule.get("setting") else [])
        if any(vals.get(k) is None for k in relevant) and rule["rule"] in ("divisible", "requires-gpus"):
            continue
        problem = rule_problem(entry.compiled, rule, vals, effective_gpus)
        if problem:
            raise RunRefused(problem, kind="rule")
    runtime = check_runtime(entry, chosen.name, max_runtime, allow_long)
    return Resolution(entry, chosen.name, vals, sources, bindings, runtime, effective_gpus, missing, warnings)


def run_meta(*, cli: str | None, git: str | None = None, dirty: bool | None = None, preset: str | None = None,
             parents: Iterable = (), pipeline: str | None = None, step: str | None = None, label: str | None = None,
             by: str | None = None, submitted: str | None = None) -> str:
    """``PAI_RUN_META``: compact JSON, at most 1024 bytes. The label is short and never confidential."""
    if label is not None:
        if len(label) > 40:
            raise RunRefused("--label is at most 40 characters")
        _refuse_secret("--label", label)
        problem = names.control_problem(label, allow_newline=False)
        if problem:
            raise RunRefused(f"--label {problem}")
    meta = {"v": 1, "cli": cli, "git": git, "dirty": dirty, "preset": preset, "parents": list(parents),
            "pipeline": pipeline, "step": step, "label": label, "by": by, "submitted": submitted}
    text = json.dumps(meta, separators=(",", ":"), ensure_ascii=True)
    if len(text.encode()) > RUN_META_BUDGET_BYTES:
        raise RunRefused(f"the run metadata is {len(text.encode())} bytes, above {RUN_META_BUDGET_BYTES}: use fewer "
                         "--after runs or a shorter label")
    return text


def env_size(items: list) -> int:
    return len(json.dumps(items, separators=(",", ":")))


def request_env(resolution: Resolution, *, backend: str, run_id: str, meta: str, timeout_s: int | None = None,
                legacy: bool = False, layout: RunLayout | None = None, extra: Iterable = ()) -> list:
    """The ``envVars`` of the EDH form for ``backend`` (``batch`` or ``eks``), in the order the CLI sends them."""
    check_run_name(run_id)
    if len(meta.encode()) > RUN_META_BUDGET_BYTES:
        raise RunRefused(f"PAI_RUN_META is above {RUN_META_BUDGET_BYTES} bytes")
    entry = resolution.entry
    timeout = int(timeout_s if timeout_s is not None else resolution.max_runtime_s)
    items = [{"name": "PAI_RUN_ID", "value": run_id}, {"name": "PAI_RUN_META", "value": meta}]
    if backend == "eks":
        items.append({"name": "PAI_EDH_PROFILE", "value": entry.id})
    elif backend != "batch":
        raise ValueError(f"request_env builds EDH forms for batch and eks, not {backend!r}")
    items.append({"name": "PAI_EDH_TIMEOUT_SECONDS", "value": str(timeout)})
    items += resolution.workload_env()
    if legacy and backend == "batch":
        if entry.requires_contract:
            raise RunRefused(f"{entry.id} needs the run contract on AWS Batch, and the deployed image has none",
                             kind="needs-contract")
        if entry.outputs.get("env"):
            if layout is None or layout.outputs_bucket is None:
                raise RunRefused("legacy mode needs the outputs bucket to render the output variables; run pai edh "
                                 "init --refresh")
            items += layout.outputs_env(entry.outputs["env"])
    items += list(extra)
    size = env_size(items)
    if size > ENV_BUDGET_BYTES:
        raise RunRefused(f"the request environment is {size} bytes of JSON, above {ENV_BUDGET_BYTES}: shorten the "
                         "longest values", kind="budget")
    return items


def check_extra_env(entry: Entry, pairs: Iterable) -> list:
    """``--env NAME=VALUE`` beyond the declared settings: only when the entry allows it, and never reserved,
    declared or secret-like names, nor secret-like values."""
    pairs = list(pairs or ())
    if not pairs:
        return []
    if not entry.allow_unlisted_env:
        raise RunRefused(f"{entry.id} does not take --env: use its settings (pai edh run {entry.id} --help)",
                         kind="policy")
    declared = {s.env for s in entry.settings} | {n for i in entry.inputs for n in i.env_names()} \
        | set(entry.constants) | set(entry.outputs.get("env") or {})
    out, seen = [], set()
    for pair in pairs:
        name, sep, value = str(pair).partition("=")
        if not sep or not ENV_RE.match(name):
            raise RunRefused(f"--env {pair!r}: use NAME=VALUE with an upper-case name")
        if is_reserved_env(name) or name in CONSTANT_ONLY_ENV:
            raise RunRefused(f"--env {name}: the name is reserved")
        if secret_like_name(name):
            raise RunRefused(f"--env {name}: the name {SECRET_REFUSAL}")
        if name in declared:
            raise RunRefused(f"--env {name}: set it through the entry's setting, input or constant")
        _refuse_secret(f"--env {name}", value)
        if name in seen:
            raise RunRefused(f"--env {name} is given twice")
        seen.add(name)
        out.append({"name": name, "value": value})
    return out
