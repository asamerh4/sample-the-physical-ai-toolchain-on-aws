"""Semantic checks of catalog entries and pipelines: everything a JSON Schema cannot express.

``check_entry`` runs on a normalized entry (defaults filled, imports done) and returns issues as
``(pointer, rule, message, severity)``. The rules, by key:

- ``image``: the key exists; an entrypoint override needs the run contract on AWS Batch; ``requires_contract``
  needs contract v1.
- ``command``: no placeholders, secrets or environment literals in the command or the entrypoint.
- ``resources``: vCPUs and memory with a Batch backend; shared memory fits the memory (and the EKS memory); no
  multi-node keys; zero GPUs only without an EKS backend.
- ``backends``: at least one backend; ``preferred`` names declared backends only; development mounts exist.
- ``timeouts``: every preset runs at least 60 s and at most the entry's limit, which is at most 24 h; the
  start-up allowance is 5 min to 2 h; the upload grace is below half of every preset's runtime.
- ``settings``: names valid, not reserved, not secret-like; constraints fit the type; defaults and preset values
  satisfy them; flags unique and not reserved.
- ``env``: one variable is set by one thing only (setting, input, output, constant or secret).
- ``constants``: whole deploy-time placeholders or plain values; no secret-like values; no literal account ids,
  Region names, ARNs, IP addresses or bucket names.
- ``rules``: they name known settings, and every preset satisfies every rule.
- ``inputs``, ``outputs``, ``produces``, ``secrets``, ``next``: references resolve, kinds and attributes exist,
  templates use their phase's placeholders only, a required secret rules out an EKS backend.
- ``budget``: the largest request environment of each backend stays within 4096 bytes of JSON.

``check_pipeline`` checks a pipeline against the compiled entries: a DAG of known entries, kind-compatible
bindings, static rules, at most 20 parents per step.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pai.edh.catalog import names, values
from pai.edh.catalog.names import (
    BUCKET_PLACEHOLDERS, CONSTANT_ONLY_ENV, REGION_ENV, RUN_PLACEHOLDERS, compile_pattern, default_flag,
    duration_seconds, environment_literal, is_deploy_placeholder, is_reserved_env, looks_secret, placeholders,
    secret_like_name, whole_placeholder,
)

ERROR, WARNING = "error", "warning"
MAX_PARENTS = 20
URI_ALLOWANCE = 512           # the length assumed for an S3 URI input when the environment budget is estimated
BUCKET_ALLOWANCE = 63
META_ALLOWANCE = names.RUN_META_BUDGET_BYTES + 64   # PAI_RUN_META, with its quotes escaped inside envVars


@dataclass
class Context:
    """What an entry is checked against."""

    images: dict
    scopes: dict
    kinds: dict
    entries: dict                  # id -> normalized entry (all known entries, including disabled built-ins)
    root: Path | None = None
    issues: list = field(default_factory=list)


def _issue(out, pointer, rule, message, severity=ERROR):
    out.append((pointer, rule, message, severity))


def _esc(token) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def _regex(pattern, out, pointer, rule, what="pattern"):
    try:
        return compile_pattern(pattern)
    except re.error as exc:
        _issue(out, pointer, rule, f"the {what} is not a valid regular expression ({exc})")
        return None


def declared(entry: dict, backend: str) -> bool:
    value = (entry.get("backends") or {}).get(backend)
    if backend == "local":
        return isinstance(value, dict)
    return isinstance(value, dict)


def env_names_of_input(spec: dict) -> list:
    if spec.get("format") == "bucket-prefix":
        return [n for n in (spec.get("env_bucket"), spec.get("env_prefix")) if n]
    return [spec["env"]] if spec.get("env") else []


def _check_literal_value(out, pointer, rule, value, *, what="the value"):
    """No secrets and no environment literals in a value that is not a placeholder."""
    if looks_secret(value):
        _issue(out, pointer, rule, f"{what} looks like a secret; secrets reach a job only as a secrets entry "
                                   "(an ARN in the deployment's catalog_secrets)")
        return
    literal = environment_literal(value)
    if literal:
        _issue(out, pointer, rule, f"{what} holds {literal}; use a deploy-time placeholder such as {{aws.region}} or "
                                   "{adoption.<name>} so that the catalog stays free of environment values")


def _check_env_name(out, pointer, name, *, owner):
    if is_reserved_env(name):
        _issue(out, pointer, "env", f"{name} is reserved for the platform (PAI_, AWS_ and NVIDIA_ names); "
                                    f"a {owner} cannot set it")
    elif name in CONSTANT_ONLY_ENV:
        _issue(out, pointer, "env", f"{name} may only be set as a constant, not by a {owner}")
    elif secret_like_name(name):
        _issue(out, pointer, "env", f"{name} looks like a secret's name (TOKEN, SECRET, KEY, PASSWORD); environment "
                                    "values are visible in EDH's logs. Use a secrets entry (<NAME>_SECRET_ID)")


def setting_max_length(spec: dict) -> int:
    kind = spec.get("type")
    if kind == "string":
        return int(spec.get("max_length") or values.DEFAULT_MAX_LENGTH)
    if kind == "integer":
        bounds = [b for b in (spec.get("min"), spec.get("max")) if isinstance(b, int)]
        return max((len(str(b)) for b in bounds), default=20) if len(bounds) == 2 else 20
    if kind == "number":
        return 32
    if kind == "boolean":
        return 5
    if kind == "enum":
        return max((len(c) for c in spec.get("choices") or []), default=1)
    if kind == "duration":
        return 6
    if kind in ("s3-uri", "s3-prefix"):
        return URI_ALLOWANCE
    if kind == "sha256":
        return 64
    return values.DEFAULT_MAX_LENGTH


def _rendered_output_length(entry_id: str, template: str) -> int:
    prefix = len("edh-runs/") + len(entry_id) + 1 + names.MAX_RUN_ID_LENGTH
    sizes = {"run.id": names.MAX_RUN_ID_LENGTH, "outputs.prefix": prefix,
             "outputs.uri": len("s3://") + BUCKET_ALLOWANCE + 1 + prefix, "outputs.bucket": BUCKET_ALLOWANCE}
    text = names.PLACEHOLDER_RE.sub(lambda m: "x" * sizes.get(m.group(1), 64), template)
    return len(text)


def static_env_size(entry: dict, backend: str) -> int:
    """The JSON size of the largest ``envVars`` the CLI can send for ``entry`` on ``backend``."""
    items = []

    def add(name, length):
        items.append({"name": name, "value": "x" * length})

    add("PAI_RUN_ID", names.MAX_RUN_ID_LENGTH)
    add("PAI_RUN_META", META_ALLOWANCE)
    if backend == "eks":
        add("PAI_EDH_PROFILE", names.MAX_ID_LENGTH)
    add("PAI_EDH_TIMEOUT_SECONDS", 5)
    for spec in (entry.get("settings") or {}).values():
        add(spec["env"], setting_max_length(spec))
    for spec in (entry.get("inputs") or {}).values():
        if spec.get("format") == "bucket-prefix":
            add(spec.get("env_bucket") or "X", BUCKET_ALLOWANCE)
            add(spec.get("env_prefix") or "X", URI_ALLOWANCE)
        elif spec.get("env"):
            add(spec["env"], URI_ALLOWANCE)
    image = entry.get("image") or {}
    if backend == "batch" and not image.get("requires_contract"):
        for name, template in ((entry.get("outputs") or {}).get("env") or {}).items():
            add(name, _rendered_output_length(entry["id"], template))
    return len(json.dumps(items, separators=(",", ":")))


def _preset_values(entry: dict, preset: dict) -> dict:
    out = {key: spec.get("default") for key, spec in (entry.get("settings") or {}).items()}
    out.update((preset or {}).get("settings") or {})
    return out


def rule_problem(entry: dict, rule: dict, vals: dict, gpus: int | None = None) -> str | None:
    """Why ``rule`` fails for the setting values ``vals``, or None. ``same-bucket`` needs the run's buckets and is
    checked at run time only."""
    settings = entry.get("settings") or {}
    kind = rule.get("rule")
    gpus = (entry.get("resources") or {}).get("gpus", 0) if gpus is None else gpus
    message = rule.get("message")
    if kind == "divisible":
        value = vals.get(rule["setting"])
        divisor = gpus if rule["by"] == "gpus" else vals.get(rule["by"])
        if isinstance(value, int) and isinstance(divisor, int) and divisor > 0 and value % divisor:
            return message or f"{rule['setting']} ({value}) must be divisible by {rule['by']} ({divisor})"
        return None
    if kind in ("all-or-none", "at-most-one", "at-least-one"):
        flags = [values.is_set(settings.get(k, {}), vals.get(k)) for k in rule["settings"]]
        count = sum(flags)
        if kind == "all-or-none" and count not in (0, len(flags)):
            return message or f"set all or none of {', '.join(rule['settings'])}"
        if kind == "at-most-one" and count > 1:
            return message or f"set at most one of {', '.join(rule['settings'])}"
        if kind == "at-least-one" and count < 1:
            return message or f"set at least one of {', '.join(rule['settings'])}"
        return None
    if kind == "requires-gpus":
        spec = settings.get(rule["setting"], {})
        if values.same_value(spec, vals.get(rule["setting"]), rule["equals"]) and gpus < rule["min"]:
            return message or f"{rule['setting']}={rule['equals']} needs at least {rule['min']} GPUs (this entry has {gpus})"
        return None
    return None


def _check_template(out, pointer, rule, text, allowed: set, *, whole_only: set = frozenset(), phase: str):
    for name in placeholders(text):
        if name in whole_only:
            if whole_placeholder(text) != name:
                _issue(out, pointer, rule, f"{{{name}}} must be the whole value here")
            continue
        if not any(name == a or (a.endswith(".") and name.startswith(a)) for a in allowed):
            if is_deploy_placeholder(name) or name in RUN_PLACEHOLDERS or name.startswith(("settings.", "producer.",
                                                                                           "params.", "steps.")):
                _issue(out, pointer, "placeholders", f"{{{name}}} is not allowed here ({phase})")
            else:
                _issue(out, pointer, "placeholders", f"unknown placeholder {{{name}}}")


def _deploy_value(out, pointer, rule, value, *, what):
    """A value that may be a whole deploy-time placeholder or a plain value."""
    found = placeholders(value)
    if found:
        name = whole_placeholder(value)
        if name is None:
            _issue(out, pointer, "placeholders", f"deploy-time placeholders must be the whole value ({value!r})")
        elif not is_deploy_placeholder(name):
            phase = "a run-time placeholder" if name in RUN_PLACEHOLDERS else "not a deploy-time placeholder"
            _issue(out, pointer, "placeholders", f"{{{name}}} is {phase}; {what} accepts {{aws.region}}, "
                                                 "{outputs.bucket}, {records.uri}, {foundation.*_bucket} and "
                                                 "{adoption.<name>}")
        return
    _check_literal_value(out, pointer, rule, value, what=what)


def check_entry(entry: dict, ctx: Context) -> list:
    out: list = []
    eid = entry.get("id")
    image = entry.get("image") or {}
    entrypoint = entry.get("entrypoint") or {}
    resources = entry.get("resources") or {}
    backends = entry.get("backends") or {}
    settings = entry.get("settings") or {}
    inputs = entry.get("inputs") or {}
    constants = entry.get("constants") or {}
    outputs = entry.get("outputs") or {}
    secrets = entry.get("secrets") or {}
    presets = entry.get("presets") or {}
    limits = entry.get("limits") or {}
    has_batch, has_eks = declared(entry, "batch"), declared(entry, "eks")
    local = backends.get("local") if isinstance(backends.get("local"), dict) else None

    # --- image and command
    if image.get("key") not in ctx.images:
        _issue(out, "/image/key", "image", f"unknown image key {image.get('key')!r}; catalog.yaml (or the overlay) "
                                           f"defines: {', '.join(sorted(ctx.images)) or 'none'}")
    if image.get("contract") == "none" and entrypoint.get("entrypoint") and has_batch:
        _issue(out, "/entrypoint/entrypoint", "image", "an entrypoint override needs the run contract (contract v1) "
                                                       "on AWS Batch, which cannot override an image ENTRYPOINT")
    if image.get("requires_contract") and image.get("contract") != "v1":
        _issue(out, "/image/requires_contract", "image", "requires_contract needs contract v1")
    for field_name in ("cmd", "entrypoint"):
        for index, item in enumerate(entrypoint.get(field_name) or []):
            pointer = f"/entrypoint/{field_name}/{index}"
            if placeholders(item):
                _issue(out, pointer, "placeholders", f"placeholders are not allowed in the command "
                                                     f"({', '.join('{' + p + '}' for p in placeholders(item))})")
            _check_literal_value(out, pointer, "command", item, what="the command")

    # --- resources
    gpus = resources.get("gpus", 0)
    if has_batch:
        missing = [k for k in ("vcpus", "memory_mib") if k not in resources]
        if missing:
            _issue(out, "/resources", "resources", f"an entry with a Batch backend needs resources.{' and resources.'.join(missing)}")
    if resources.get("shm_mib") and resources.get("memory_mib") and resources["shm_mib"] > resources["memory_mib"]:
        _issue(out, "/resources/shm_mib", "resources", "shm_mib is larger than memory_mib")
    if has_eks and resources.get("shm_mib") and resources["shm_mib"] > backends["eks"]["memory_gib"] * 1024:
        _issue(out, "/resources/shm_mib", "resources", "shm_mib is larger than backends.eks.memory_gib")
    if gpus == 0 and has_eks:
        _issue(out, "/resources/gpus", "resources", "an EKS backend needs at least one GPU in this catalog version")
    node_names = {"NUM_NODES", "NNODES", "NODE_COUNT"}
    for name in node_names & (set(constants) | {s["env"] for s in settings.values()}):
        _issue(out, "/constants", "resources", f"{name}: multi-node jobs are not supported (EDH sends no node overrides)")
    ppn = constants.get("PROC_PER_NODE")
    if ppn is not None and (not str(ppn).isdigit() or int(ppn) > max(gpus, 1)):
        _issue(out, "/constants/PROC_PER_NODE", "resources", f"PROC_PER_NODE={ppn} exceeds the entry's {gpus} GPU(s); "
                                                             "multi-node jobs are not supported")

    # --- backends
    if not (has_batch or has_eks):
        _issue(out, "/backends", "backends", "an entry needs a Batch or an EKS backend (EDH runs it there; --local "
                                             "reuses the same shape)")
    for index, name in enumerate(backends.get("preferred") or []):
        if not declared(entry, name):
            _issue(out, f"/backends/preferred/{index}", "backends", f"{name} is preferred but not declared")
    if local:
        for index, mount in enumerate(local.get("dev_mounts") or []):
            src = mount.get("src", "")
            if ".." in Path(src).parts:
                _issue(out, f"/backends/local/dev_mounts/{index}/src", "backends", "development mounts stay inside the checkout")
            elif ctx.root is not None and not (Path(ctx.root) / src).exists():
                _issue(out, f"/backends/local/dev_mounts/{index}/src", "backends", f"{src} does not exist in the checkout")

    # --- timeouts
    limit_s = _duration(out, "/limits/max_runtime", limits.get("max_runtime"))
    startup_s = _duration(out, "/limits/startup_allowance", limits.get("startup_allowance"))
    grace_s = _duration(out, "/limits/upload_grace", limits.get("upload_grace")) if limits.get("upload_grace") else None
    if limit_s is not None and not names.MIN_RUNTIME_S <= limit_s <= names.MAX_RUNTIME_CAP_S:
        _issue(out, "/limits/max_runtime", "timeouts", "limits.max_runtime must be between 60 s and 24 h")
    if startup_s is not None and not names.STARTUP_MIN_S <= startup_s <= names.STARTUP_MAX_S:
        _issue(out, "/limits/startup_allowance", "timeouts", "limits.startup_allowance must be between 5 min and 2 h")
    if grace_s is not None and grace_s < 60:
        _issue(out, "/limits/upload_grace", "timeouts", "limits.upload_grace must be at least 60 s")
    for name in ("default_preset", "portal_preset"):
        if entry.get(name) not in presets:
            _issue(out, f"/{name}", "presets", f"{name} {entry.get(name)!r} is not one of the presets "
                                               f"({', '.join(presets)})")
    for pname, preset in presets.items():
        base = f"/presets/{_esc(pname)}"
        run_s = _duration(out, f"{base}/max_runtime", preset.get("max_runtime"))
        if run_s is None:
            continue
        if run_s < names.MIN_RUNTIME_S:
            _issue(out, f"{base}/max_runtime", "timeouts", "a preset must allow at least 60 s")
        if limit_s is not None and run_s > limit_s:
            _issue(out, f"{base}/max_runtime", "timeouts", f"the preset's max_runtime is above limits.max_runtime "
                                                           f"({limits.get('max_runtime')})")
        expected = (preset.get("expected") or {}).get("duration")
        if expected:
            exp_s = _duration(out, f"{base}/expected/duration", expected)
            if exp_s is not None and exp_s > run_s:
                _issue(out, f"{base}/expected/duration", "timeouts", "the expected duration is above the preset's "
                                                                     "max_runtime, so the run would always time out")
        grace = names.upload_grace_seconds(run_s, grace_s)
        if grace * 2 >= run_s:
            _issue(out, f"{base}/max_runtime", "timeouts", f"the upload grace ({names.format_duration(grace)}) must be "
                                                           f"below half of the preset's max_runtime")
        for key, value in (preset.get("settings") or {}).items():
            pointer = f"{base}/settings/{_esc(key)}"
            if key not in settings:
                _issue(out, pointer, "presets", f"unknown setting {key!r}")
                continue
            try:
                values.check_value(settings[key], value, key=key)
            except ValueError as exc:
                _issue(out, pointer, "presets", str(exc))

    # --- settings
    flags: dict = {}
    for key, spec in settings.items():
        base = f"/settings/{_esc(key)}"
        if secret_like_name(key):
            _issue(out, base, "settings", f"setting {key!r} looks like a secret; settings are never secret")
        _check_env_name(out, f"{base}/env", spec["env"], owner="setting")
        kind = spec["type"]
        for attribute, allowed_types in (("choices", {"enum"}), ("pattern", {"string"}), ("max_length", {"string"}),
                                         ("format", {"boolean"}), ("min", {"integer", "number"}),
                                         ("max", {"integer", "number"})):
            if attribute in spec and kind not in allowed_types:
                _issue(out, f"{base}/{attribute}", "settings", f"{attribute} does not apply to a {kind} setting")
        if "pattern" in spec:
            _regex(spec["pattern"], out, f"{base}/pattern", "settings")
        if spec.get("min") is not None and spec.get("max") is not None and kind in ("integer", "number"):
            try:
                low, high = values._decimal(spec["min"]), values._decimal(spec["max"])
                if low > high:
                    _issue(out, base, "settings", "min is above max")
            except Exception:  # noqa: BLE001 - reported by the schema
                pass
        if "default" in spec:
            try:
                values.check_value(spec, spec["default"], key=key)
            except ValueError as exc:
                _issue(out, f"{base}/default", "settings", str(exc))
            else:
                if isinstance(spec["default"], str):
                    _check_literal_value(out, f"{base}/default", "settings", spec["default"], what="the default")
                    if placeholders(spec["default"]):
                        _issue(out, f"{base}/default", "placeholders", "setting defaults cannot hold placeholders; "
                                                                       "deployment values are constants or input defaults")
        flag = spec.get("flag") or default_flag(key)
        _flag(out, f"{base}/flag", flag, flags, f"setting {key}")
        if kind == "boolean":
            _flag(out, f"{base}/flag", "--no-" + flag[2:], flags, f"setting {key}")

    # --- inputs
    for key, spec in inputs.items():
        base = f"/inputs/{_esc(key)}"
        if secret_like_name(key):
            _issue(out, base, "inputs", f"input {key!r} looks like a secret")
        fmt = spec["format"]
        for index, name in enumerate(env_names_of_input(spec)):
            _check_env_name(out, f"{base}/{'env' if fmt != 'bucket-prefix' else ('env_bucket', 'env_prefix')[index]}",
                            name, owner="input")
        if fmt == "bucket-prefix":
            if spec.get("env_bucket") == spec.get("env_prefix"):
                _issue(out, base, "inputs", "env_bucket and env_prefix must differ")
            for name in ("default", "local"):
                if name in spec:
                    _issue(out, f"{base}/{name}", "inputs", f"{name} is not supported for a bucket-prefix input")
        elif "env_bucket" in spec or "env_prefix" in spec:
            _issue(out, base, "inputs", "env_bucket and env_prefix are for bucket-prefix inputs; use env")
        kinds = spec.get("kinds") or []
        scopes = spec.get("scopes") or []
        if not kinds and not scopes:
            _issue(out, base, "inputs", "an input needs read scopes or artifact kinds, or the job role cannot read it")
        for index, kind in enumerate(kinds):
            if kind not in ctx.kinds:
                _issue(out, f"{base}/kinds/{index}", "inputs", f"unknown artifact kind {kind!r}")
        for index, scope in enumerate(scopes):
            if scope not in ctx.scopes:
                _issue(out, f"{base}/scopes/{index}", "inputs", f"unknown read scope {scope!r}")
        for index, req in enumerate(spec.get("require") or []):
            if not kinds:
                _issue(out, f"{base}/require", "inputs", "require needs kinds (it checks the producer's attributes)")
                break
            for kind in kinds:
                attributes = (ctx.kinds.get(kind) or {}).get("attributes") or []
                if kind in ctx.kinds and req["attribute"] not in attributes:
                    _issue(out, f"{base}/require/{index}/attribute", "inputs",
                           f"artifact kind {kind} has no attribute {req['attribute']!r}")
            if "matches" in req:
                _regex(req["matches"], out, f"{base}/require/{index}/matches", "inputs")
        if "default" in spec:
            _deploy_value(out, f"{base}/default", "inputs", spec["default"], what="an input default")
            if not placeholders(spec["default"]):
                try:
                    values.check_s3(spec["default"], fmt, key)
                except ValueError as exc:
                    _issue(out, f"{base}/default", "inputs", str(exc))
        if "derive" in spec:
            _check_derive(out, f"{base}/derive", spec["derive"], entry, ctx)
        local_spec = spec.get("local") or {}
        for index, name in enumerate(local_spec.get("unset") or []):
            if name not in env_names_of_input(spec):
                _issue(out, f"{base}/local/unset/{index}", "inputs", f"{name} is not a variable of this input", WARNING)
        if local_spec.get("env"):
            _check_env_name(out, f"{base}/local/env", local_spec["env"], owner="input")
        _flag(out, f"{base}/flag", spec.get("flag") or default_flag(key), flags, f"input {key}")

    # --- one variable, one owner
    owners: dict = {}

    def own(name, owner, pointer):
        if name in owners and owners[name][0] != owner:
            _issue(out, pointer, "env", f"{name} is set by both {owners[name][0]} and {owner}")
        owners.setdefault(name, (owner, pointer))

    for key, spec in settings.items():
        own(spec["env"], f"setting {key}", f"/settings/{_esc(key)}/env")
    for key, spec in inputs.items():
        for name in env_names_of_input(spec):
            own(name, f"input {key}", f"/inputs/{_esc(key)}")
    for name in (outputs.get("env") or {}):
        own(name, "outputs.env", f"/outputs/env/{_esc(name)}")
    for name in constants:
        own(name, "a constant", f"/constants/{_esc(name)}")
    for key, spec in secrets.items():
        own(spec["env"], f"secret {key}", f"/secrets/{_esc(key)}/env")

    # --- constants
    for name, value in constants.items():
        pointer = f"/constants/{_esc(name)}"
        if name in REGION_ENV:
            if value != "{aws.region}":
                _issue(out, pointer, "constants", f"{name} may only be set to {{aws.region}}")
            continue
        if is_reserved_env(name):
            _issue(out, pointer, "constants", f"{name} is reserved for the platform (PAI_, AWS_ and NVIDIA_ names)")
            continue
        if secret_like_name(name):
            _issue(out, pointer, "constants", f"{name} looks like a secret's name; secrets reach a job only as a "
                                              "secrets entry")
        _deploy_value(out, pointer, "constants", value, what="a constant")
    for group, spec in (entry.get("constant_groups") or {}).items():
        for index, member in enumerate(spec["members"]):
            if member not in constants:
                _issue(out, f"/constant_groups/{_esc(group)}/members/{index}", "constants", f"{member} is not a constant")
    for index, name in enumerate(entry.get("reads_constants") or []):
        if name not in constants:
            _issue(out, f"/reads_constants/{index}", "constants", f"{name} is not a constant")
        elif not whole_placeholder(constants[name]):
            _issue(out, f"/reads_constants/{index}", "constants", f"{name} must be a deploy-time placeholder (an S3 URI "
                                                                  "of the deployment)")
    warn = entry.get("warn_unless")
    if warn:
        for index, ref in enumerate(warn["any_of"]):
            kind, _, name = ref.partition(":")
            known = (entry.get("constant_groups") or {}) if kind == "group" else secrets
            if name not in known:
                _issue(out, f"/warn_unless/any_of/{index}", "constants", f"{ref} names no {kind} of this entry")

    # --- rules
    for index, rule in enumerate(entry.get("rules") or []):
        pointer = f"/rules/{index}"
        kind = rule["rule"]
        referenced = rule.get("settings") or ([rule["setting"]] if "setting" in rule else [])
        for key in referenced:
            if key not in settings:
                _issue(out, pointer, "rules", f"the rule names the unknown setting {key!r}")
        if kind == "divisible":
            if rule["setting"] in settings and settings[rule["setting"]]["type"] != "integer":
                _issue(out, pointer, "rules", "divisible applies to integer settings")
            if rule["by"] != "gpus" and (rule["by"] not in settings or settings[rule["by"]]["type"] != "integer"):
                _issue(out, pointer, "rules", f"divisible by {rule['by']!r}: use gpus or an integer setting")
        if kind == "requires-gpus" and rule["setting"] in settings:
            try:
                values.check_value(settings[rule["setting"]], rule["equals"], key=rule["setting"])
            except ValueError as exc:
                _issue(out, f"{pointer}/equals", "rules", str(exc))
        if kind == "same-bucket" and rule["input"] not in inputs:
            _issue(out, pointer, "rules", f"the rule names the unknown input {rule['input']!r}")
        if any(key not in settings for key in referenced) or kind == "same-bucket":
            continue
        for pname, preset in presets.items():
            problem = rule_problem(entry, rule, _preset_values(entry, preset))
            if problem:
                _issue(out, pointer, "rules", f"preset {pname}: {problem}")

    # --- outputs
    run_allowed = set(RUN_PLACEHOLDERS)
    for name, template in (outputs.get("env") or {}).items():
        pointer = f"/outputs/env/{_esc(name)}"
        _check_env_name(out, pointer, name, owner="output")
        _check_template(out, pointer, "outputs", template, run_allowed, whole_only={"outputs.bucket"},
                        phase="outputs.env takes {run.id}, {outputs.prefix}, {outputs.uri} and a whole {outputs.bucket}")
        _check_literal_value(out, pointer, "outputs", names.PLACEHOLDER_RE.sub("", template), what="the output value")
    artifact_names = set()
    for index, artifact in enumerate(outputs.get("artifacts") or []):
        pointer = f"/outputs/artifacts/{index}"
        glob = artifact["glob"]
        if glob.startswith("/") or ".." in glob.split("/"):
            _issue(out, f"{pointer}/glob", "outputs", "artifact globs are relative to the run's outputs prefix")
        if artifact.get("kind") and artifact["kind"] not in ctx.kinds:
            _issue(out, f"{pointer}/kind", "outputs", f"unknown artifact kind {artifact['kind']!r}")
        if artifact["name"] in artifact_names:
            _issue(out, f"{pointer}/name", "outputs", f"artifact name {artifact['name']!r} is used twice")
        artifact_names.add(artifact["name"])
    groups: set = set()
    progress = outputs.get("progress")
    if progress:
        compiled = _regex(progress["log_pattern"], out, "/outputs/progress/log_pattern", "outputs", "progress pattern")
        if compiled is not None:
            missing = {"current", "total"} - set(compiled.groupindex)
            if missing:
                _issue(out, "/outputs/progress/log_pattern", "outputs", f"the progress pattern needs the named groups "
                                                                        f"{', '.join(sorted(missing))}")
            groups |= set(compiled.groupindex)
    metrics = outputs.get("metrics")
    if metrics:
        if metrics.get("log_pattern"):
            compiled = _regex(metrics["log_pattern"], out, "/outputs/metrics/log_pattern", "outputs", "metrics pattern")
            if compiled is not None:
                if not compiled.groupindex:
                    _issue(out, "/outputs/metrics/log_pattern", "outputs", "the metrics pattern needs named groups "
                                                                           "(?P<name>...)")
                groups |= set(compiled.groupindex)
        if metrics.get("file") and (metrics["file"].startswith("/") or ".." in metrics["file"].split("/")):
            _issue(out, "/outputs/metrics/file", "outputs", "the metrics file is relative to outputs.local_dir")
        if metrics.get("file") and not outputs.get("local_dir"):
            _issue(out, "/outputs/metrics/file", "outputs", "a metrics file needs outputs.local_dir")
        result = metrics.get("result")
        if result and not metrics.get("file") and not metrics.get("format"):
            for name in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", result):
                if name not in groups:
                    _issue(out, "/outputs/metrics/result", "outputs", f"the result names {{{name}}}, which no pattern "
                                                                      "captures")
        if not metrics.get("log_pattern") and not metrics.get("file"):
            _issue(out, "/outputs/metrics", "outputs", "metrics need a log_pattern or a file")

    # --- produces
    for index, produced in enumerate(entry.get("produces") or []):
        pointer = f"/produces/{index}"
        kind = produced["kind"]
        if kind not in ctx.kinds:
            _issue(out, f"{pointer}/kind", "produces", f"unknown artifact kind {kind!r}")
            continue
        declared_attributes = (ctx.kinds[kind] or {}).get("attributes") or []
        for name, template in (produced.get("attributes") or {}).items():
            at = f"{pointer}/attributes/{_esc(name)}"
            if name not in declared_attributes:
                _issue(out, at, "produces", f"artifact kind {kind} has no attribute {name!r}")
            for ref in placeholders(template):
                if not ref.startswith("settings.") or ref.split(".", 1)[1] not in settings:
                    _issue(out, at, "placeholders", f"{{{ref}}}: attributes may use {{settings.<key>}} of this entry only")

    # --- secrets
    for key, spec in secrets.items():
        if spec.get("required") and has_eks:
            _issue(out, f"/secrets/{_esc(key)}", "secrets", "a required secret rules out an EKS backend: the EKS job "
                                                            "role has no Secrets Manager access (set backends.eks: false)")

    # --- next and replaced_by
    produced_kinds = {p["kind"] for p in entry.get("produces") or []}
    for index, hook in enumerate(entry.get("next") or []):
        pointer = f"/next/{index}"
        target = ctx.entries.get(hook["entry"])
        if target is None:
            _issue(out, f"{pointer}/entry", "next", f"unknown entry {hook['entry']!r}")
            continue
        target_input = (target.get("inputs") or {}).get(hook["input"])
        if target_input is None:
            _issue(out, f"{pointer}/input", "next", f"{hook['entry']} has no input {hook['input']!r}")
        elif not produced_kinds & set(target_input.get("kinds") or []):
            _issue(out, f"{pointer}/input", "next", f"{hook['entry']}.{hook['input']} accepts none of the kinds this "
                                                    "entry produces")
        for name, value in (hook.get("when") or {}).items():
            if name not in settings:
                _issue(out, f"{pointer}/when/{_esc(name)}", "next", f"unknown setting {name!r}")
                continue
            try:
                values.check_value(settings[name], value, key=name)
            except ValueError as exc:
                _issue(out, f"{pointer}/when/{_esc(name)}", "next", str(exc))
    if entry.get("replaced_by") and entry["replaced_by"] not in ctx.entries:
        _issue(out, "/replaced_by", "next", f"unknown entry {entry['replaced_by']!r}")

    # --- environment budget
    for backend in ("batch", "eks"):
        if declared(entry, backend):
            size = static_env_size(entry, backend)
            if size > names.ENV_BUDGET_BYTES:
                _issue(out, "/settings", "budget", f"the largest {backend} request environment is {size} bytes of JSON, "
                                                   f"above {names.ENV_BUDGET_BYTES}: lower max_length of the string "
                                                   "settings")
    return out


def _duration(out, pointer, text):
    if text is None:
        return None
    try:
        return duration_seconds(text)
    except ValueError as exc:
        _issue(out, pointer, "timeouts", str(exc))
        return None


def _flag(out, pointer, flag, flags: dict, owner: str):
    if flag in names.RESERVED_FLAGS:
        _issue(out, pointer, "settings", f"{flag} is a run option of `pai edh run`; choose another flag")
    elif flag in flags and flags[flag] != owner:
        _issue(out, pointer, "settings", f"{flag} is used by both {flags[flag]} and {owner}")
    flags.setdefault(flag, owner)


def _check_derive(out, pointer, text, entry, ctx):
    inputs = entry.get("inputs") or {}
    for name in placeholders(text):
        parts = name.split(".")
        if parts[0] == "settings" and len(parts) == 2:
            if parts[1] not in (entry.get("settings") or {}):
                _issue(out, pointer, "placeholders", f"{{{name}}}: unknown setting")
            continue
        if parts[0] == "producer" and len(parts) == 4 and parts[2] == "inputs":
            source = inputs.get(parts[1])
            if source is None or not source.get("kinds"):
                _issue(out, pointer, "placeholders", f"{{{name}}}: {parts[1]} is not an input with artifact kinds")
                continue
            producers = [e for e in ctx.entries.values()
                         if {p["kind"] for p in e.get("produces") or []} & set(source["kinds"])]
            if producers and not any(parts[3] in (p.get("inputs") or {}) for p in producers):
                _issue(out, pointer, "placeholders", f"{{{name}}}: no producer of {', '.join(source['kinds'])} has an "
                                                     f"input {parts[3]!r}")
            continue
        _issue(out, pointer, "placeholders", f"{{{name}}} is not allowed in derive (use {{settings.<key>}} or "
                                             "{producer.<input>.inputs.<name>})")


# --------------------------------------------------------------------------------------------------- pipelines

def topological_order(steps: dict, edges: dict) -> list | None:
    """A topological order of ``steps`` (parents first, ties in source order), or None for a cycle."""
    order, done, visiting = [], set(), set()

    def visit(step) -> bool:
        if step in done:
            return True
        if step in visiting:
            return False
        visiting.add(step)
        for parent in edges.get(step, ()):
            if parent in steps and not visit(parent):
                return False
        visiting.discard(step)
        done.add(step)
        order.append(step)
        return True

    for step in steps:
        if not visit(step):
            return None
    return order


def check_pipeline(doc: dict, entries: dict, kinds: dict) -> tuple:
    """``(compiled, issues)``. ``entries`` are the compiled entries of the effective catalog."""
    out: list = []
    params = doc.get("params") or {}
    steps = doc.get("steps") or {}
    compiled_params = {}
    for name, spec in params.items():
        spec = {k: v for k, v in spec.items() if k != "help"}
        spec.setdefault("required", False)
        compiled_params[name] = spec
        if "default" in spec:
            try:
                _check_param(spec, spec["default"], name)
            except ValueError as exc:
                _issue(out, f"/params/{_esc(name)}/default", "pipelines", str(exc))
        if "choices" in spec and spec["type"] != "enum":
            _issue(out, f"/params/{_esc(name)}/choices", "pipelines", "choices apply to enum params")
    edges: dict = {}
    compiled_steps = {}
    for sname, step in steps.items():
        base = f"/steps/{_esc(sname)}"
        entry = entries.get(step["entry"])
        after = list(step.get("after") or [])
        if entry is None:
            _issue(out, f"{base}/entry", "pipelines", f"unknown or disabled entry {step['entry']!r}")
            edges[sname] = after
            continue
        preset = step.get("preset") or entry["default_preset"]
        if preset not in entry["presets"]:
            _issue(out, f"{base}/preset", "pipelines", f"{step['entry']} has no preset {preset!r}")
        settings = entry["settings"]
        vals = {k: s.get("default") for k, s in settings.items()}
        vals.update((entry["presets"].get(preset) or {}).get("settings") or {})
        for key, value in (step.get("set") or {}).items():
            pointer = f"{base}/set/{_esc(key)}"
            if key not in settings:
                _issue(out, pointer, "pipelines", f"{step['entry']} has no setting {key!r}")
                continue
            name = whole_placeholder(value) if isinstance(value, str) else None
            if name and name.startswith("params."):
                param = params.get(name.split(".", 1)[1])
                if param is None:
                    _issue(out, pointer, "pipelines", f"{{{name}}}: unknown param")
                    continue
                if not _param_fits(param, settings[key]):
                    _issue(out, pointer, "pipelines", f"param {name.split('.', 1)[1]} ({param['type']}) does not fit "
                                                      f"the {settings[key]['type']} setting {key}")
                vals[key] = param.get("default", vals.get(key))
                continue
            if isinstance(value, str) and placeholders(value):
                _issue(out, pointer, "placeholders", "set values are literal or a whole {params.<name>}")
                continue
            try:
                vals[key] = values.check_value(settings[key], value, key=key)
            except ValueError as exc:
                _issue(out, pointer, "pipelines", str(exc))
        for rule in entry.get("rules") or []:
            if rule["rule"] == "same-bucket":
                continue
            problem = rule_problem(entry, rule, vals)
            if problem:
                _issue(out, f"{base}/set", "rules", f"step {sname}: {problem}")
        for key, value in (step.get("inputs") or {}).items():
            pointer = f"{base}/inputs/{_esc(key)}"
            spec = entry["inputs"].get(key)
            if spec is None:
                _issue(out, pointer, "pipelines", f"{step['entry']} has no input {key!r}")
                continue
            name = whole_placeholder(value)
            if name and name.startswith("steps.") and name.endswith(".outputs") and name.count(".") == 2:
                parent = name.split(".")[1]
                if parent not in steps:
                    _issue(out, pointer, "pipelines", f"{{{name}}}: unknown step {parent!r}")
                    continue
                if parent not in after:
                    after.append(parent)
                producer = entries.get(steps[parent]["entry"])
                if producer is not None:
                    _check_binding(out, pointer, producer, steps[parent], spec, key, kinds)
            elif name and name.startswith("params."):
                param = params.get(name.split(".", 1)[1])
                if param is None:
                    _issue(out, pointer, "pipelines", f"{{{name}}}: unknown param")
                elif param["type"] not in ("string", spec["format"]) and not (
                        spec["format"] == "bucket-prefix" and param["type"] == "s3-prefix"):
                    _issue(out, pointer, "pipelines", f"param {name.split('.', 1)[1]} ({param['type']}) does not fit the "
                                                      f"{spec['format']} input {key}")
            elif placeholders(value):
                _issue(out, pointer, "placeholders", "inputs are an S3 URI, {params.<name>} or {steps.<step>.outputs}")
            else:
                try:
                    values.check_s3(value, "s3-prefix" if spec["format"] == "bucket-prefix" else spec["format"], key)
                except ValueError as exc:
                    _issue(out, pointer, "pipelines", str(exc))
                literal = environment_literal(value)
                if literal and not names.S3_URI_RE.match(value):
                    _issue(out, pointer, "pipelines", f"the input holds {literal}")
        for index, parent in enumerate(after):
            if parent not in steps:
                _issue(out, f"{base}/after/{index}", "pipelines", f"unknown step {parent!r}")
        if len(after) > MAX_PARENTS:
            _issue(out, f"{base}/after", "pipelines", f"at most {MAX_PARENTS} parents per step")
        for key, spec in entry["inputs"].items():
            if spec.get("required") and key not in (step.get("inputs") or {}) and not spec.get("default") \
                    and not spec.get("derive"):
                _issue(out, f"{base}/inputs", "pipelines", f"{step['entry']} needs the input {key}")
        if step.get("max_runtime"):
            try:
                seconds = duration_seconds(step["max_runtime"])
                if seconds > duration_seconds(entry["limits"]["max_runtime"]):
                    _issue(out, f"{base}/max_runtime", "pipelines", f"above the limit of {step['entry']} "
                                                                    f"({entry['limits']['max_runtime']})")
            except ValueError as exc:
                _issue(out, f"{base}/max_runtime", "pipelines", str(exc))
        edges[sname] = after
        compiled_step = {"entry": step["entry"], "preset": preset, "backend": step.get("backend", "auto"),
                         "set": dict(step.get("set") or {}), "inputs": dict(step.get("inputs") or {}), "after": after}
        if step.get("max_runtime"):
            compiled_step["max_runtime"] = step["max_runtime"]
        compiled_steps[sname] = compiled_step
    order = topological_order(steps, edges)
    if order is None:
        _issue(out, "/steps", "pipelines", "the steps form a cycle")
        order = list(steps)
    for name in params:
        used = any(f"{{params.{name}}}" in json.dumps(step) for step in steps.values())
        if not used:
            _issue(out, f"/params/{_esc(name)}", "pipelines", f"param {name} is not used", WARNING)
    compiled = {"id": doc["id"], "version": doc["version"], "params": compiled_params, "steps": compiled_steps,
                "order": {"params": list(params), "steps": order}}
    return compiled, out


def _check_param(spec, value, name):
    kind = spec["type"]
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name}: expected an integer")
        if spec.get("min") is not None and value < spec["min"] or spec.get("max") is not None and value > spec["max"]:
            raise ValueError(f"{name}: {value} is out of range")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{name}: expected true or false")
    elif kind == "enum":
        if value not in (spec.get("choices") or []):
            raise ValueError(f"{name}: {value!r} is not one of the choices")
    elif kind in ("s3-uri", "s3-prefix"):
        values.check_s3(value, kind, name)
    elif not isinstance(value, str):
        raise ValueError(f"{name}: expected a string")


def _param_fits(param: dict, setting: dict) -> bool:
    ptype, stype = param["type"], setting["type"]
    if ptype == stype:
        return True
    if stype == "integer":
        return ptype == "integer"
    if stype == "boolean":
        return ptype == "boolean"
    return ptype in ("string", "enum") and stype in ("string", "enum", "duration", "number", "sha256", "s3-uri",
                                                      "s3-prefix")


def _check_binding(out, pointer, producer: dict, producer_step: dict, spec: dict, key: str, kinds: dict):
    """A step input bound to another step's outputs: kinds match and the error-level ``require`` holds."""
    accepted = set(spec.get("kinds") or [])
    produced = [p for p in producer.get("produces") or [] if p["kind"] in accepted]
    if not produced:
        _issue(out, pointer, "pipelines", f"{producer['id']} produces none of {', '.join(sorted(accepted)) or 'no kind'} "
                                          f"that input {key} accepts")
        return
    vals = {k: s.get("default") for k, s in producer["settings"].items()}
    preset = producer_step.get("preset") or producer["default_preset"]
    vals.update((producer["presets"].get(preset) or {}).get("settings") or {})
    for name, value in (producer_step.get("set") or {}).items():
        if not (isinstance(value, str) and placeholders(value)):
            vals[name] = value
    attributes = {}
    for name, template in (produced[0].get("attributes") or {}).items():
        refs = placeholders(template)
        if not refs:
            attributes[name] = template
        elif whole_placeholder(template) and refs[0].startswith("settings.") and vals.get(refs[0][9:]) is not None:
            attributes[name] = str(vals[refs[0][9:]]).lower() if isinstance(vals[refs[0][9:]], bool) else str(vals[refs[0][9:]])
    for req in spec.get("require") or []:
        value = attributes.get(req["attribute"])
        if value is None:
            continue
        ok = value == req["equals"] if "equals" in req else bool(compile_pattern(req["matches"]).search(value))
        if not ok and req.get("severity", "error") == "error":
            _issue(out, pointer, "pipelines", f"input {key} requires {req['attribute']}="
                                              f"{req.get('equals', req.get('matches'))}, but the step produces "
                                              f"{req['attribute']}={value}")
